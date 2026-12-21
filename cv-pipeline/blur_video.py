"""
Goaldle Offline CV Blurring Pipeline (v2)

Key improvements over the original frame-by-frame yolov8s-seg pipeline:
1. Stronger segmentation model (default: yolo11x-seg.pt, configurable) at high
   inference resolution (imgsz=1280) and lower confidence threshold (0.18) so
   distant players and diving goalkeepers are reliably caught.
2. Temporal track persistence & mask propagation: stores each tracked player's
   last valid mask and warps it forward by velocity for up to `max_hold_frames`
   when a detection briefly drops, eliminating frame-to-frame blinking.
3. Morphological dilation + temporal mask EMA smoothing to prevent limbs,
   boots, and jersey edges from leaking out.
4. Zero-kit-bleed anonymization styles (`silhouette`, `pixelate`, `blur`) so
   distinctive kit colors (e.g., Inter Miami pink) do not give away the club.
5. Automatic static HUD / scoreboard / broadcast-logo masking using temporal
   pixel variance in the top/bottom overlay bands.
6. Automatic ffmpeg H.264 re-encoding (`-crf 24 -movflags +faststart -an`) to
   shrink 30-58 MB OpenCV outputs down to ~1-3 MB web-ready clips and strip
   commentary audio.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment


@dataclass
class TrackState:
    track_id: int
    bbox: Tuple[int, int, int, int]
    centroid: Tuple[float, float]
    mask: np.ndarray  # float32 [0..1] at frame resolution
    velocity: Tuple[float, float] = (0.0, 0.0)
    missed_frames: int = 0


def _iou(b1: Tuple[int, int, int, int], b2: Tuple[int, int, int, int]) -> float:
    x1 = max(b1[0], b2[0])
    y1 = max(b1[1], b2[1])
    x2 = min(b1[2], b2[2])
    y2 = min(b1[3], b2[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = float((x2 - x1) * (y2 - y1))
    a1 = float(max(1, (b1[2] - b1[0]) * (b1[3] - b1[1])))
    a2 = float(max(1, (b2[2] - b2[0]) * (b2[3] - b2[1])))
    return inter / max(1e-6, a1 + a2 - inter)


def _shift_mask(mask: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Warp a 2D mask by (dx, dy) pixels."""
    h, w = mask.shape[:2]
    M = np.float32([[1.0, 0.0, dx], [0.0, 1.0, dy]])
    return cv2.warpAffine(
        mask,
        M,
        (w, h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.0,
    )


def detect_static_hud_mask(
    video_path: str,
    sample_count: int = 24,
    top_ratio: float = 0.18,
    bottom_ratio: float = 0.14,
) -> Optional[np.ndarray]:
    """
    Detect static broadcast overlays (scoreboards, clocks, channel logos) in the
    top and bottom bands of the video by measuring per-pixel temporal std dev
    and local edge density.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total_frames < 8:
        cap.release()
        return None

    indices = np.linspace(0, max(0, total_frames - 1), min(sample_count, total_frames), dtype=int)
    frames = []
    for idx in indices:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
        ok, frame = cap.read()
        if ok and frame is not None:
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32))
    cap.release()

    if len(frames) < 6:
        return None

    stack = np.stack(frames, axis=0)  # (T, H, W)
    h, w = stack.shape[1:]
    temporal_std = np.std(stack, axis=0)
    median_frame = np.median(stack, axis=0).astype(np.uint8)

    # HUD regions have very low temporal variance AND crisp local edges (text/boxes)
    edges = cv2.Canny(median_frame, 60, 160)
    edge_dilate = cv2.dilate(edges, np.ones((15, 15), np.uint8), iterations=1)

    static_pixels = (temporal_std < 6.5) & (edge_dilate > 0)

    # Restrict to top and bottom broadcast overlay bands
    band_mask = np.zeros((h, w), dtype=bool)
    band_mask[: int(h * top_ratio), :] = True
    band_mask[int(h * (1.0 - bottom_ratio)) :, :] = True

    hud_raw = (static_pixels & band_mask).astype(np.uint8) * 255
    if hud_raw.sum() == 0:
        return None

    # Close gaps inside scorebug boxes and filter out tiny noise speckles
    kernel_close = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 15))
    hud_closed = cv2.morphologyEx(hud_raw, cv2.MORPH_CLOSE, kernel_close)

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(hud_closed, connectivity=8)
    hud_clean = np.zeros((h, w), dtype=np.uint8)
    min_hud_area = int(0.0012 * h * w)
    max_hud_area = int(0.12 * h * w)  # avoid masking whole sky/crowd if camera is static

    for label_id in range(1, num_labels):
        area = stats[label_id, cv2.CC_STAT_AREA]
        if min_hud_area <= area <= max_hud_area:
            x = stats[label_id, cv2.CC_STAT_LEFT]
            y = stats[label_id, cv2.CC_STAT_TOP]
            bw = stats[label_id, cv2.CC_STAT_WIDTH]
            bh = stats[label_id, cv2.CC_STAT_HEIGHT]
            pad = max(6, int(0.008 * w))
            cv2.rectangle(
                hud_clean,
                (max(0, x - pad), max(0, y - pad)),
                (min(w - 1, x + bw + pad), min(h - 1, y + bh + pad)),
                255,
                thickness=-1,
            )

    if hud_clean.sum() == 0:
        return None

    return cv2.GaussianBlur(hud_clean.astype(np.float32) / 255.0, (21, 21), 7.0)


class GoaldleBlurPipeline:
    """Offline football player segmentation, tracking, and anonymization."""

    def __init__(
        self,
        model_name: str = "yolo26x-seg.pt",
        sam_model: Optional[str] = "sam2.1_l.pt",
        use_sam3: bool = False,
        sam3_model: str = "sam3.pt",
        conf: float = 0.18,
        imgsz: int = 1280,
        style: str = "frosted_glass",
        max_hold_frames: int = 4,
        temporal_smooth: float = 0.22,
        mask_hud: bool = True,
    ):
        import torch
        from ultralytics import YOLO, SAM

        self.device = 0 if torch.cuda.is_available() else "cpu"
        self.use_half = torch.cuda.is_available()
        self.use_sam3 = use_sam3
        self.sam3_model = sam3_model
        self.model = None if use_sam3 else YOLO(model_name)
        self.sam = None if use_sam3 else (SAM(sam_model) if sam_model else None)
        self.conf = conf
        self.imgsz = imgsz
        self.style = style
        self.max_hold_frames = max_hold_frames
        self.temporal_smooth = temporal_smooth
        self.mask_hud = mask_hud

        self.tracks: Dict[int, TrackState] = {}
        self.next_track_id = 0
        self.prev_union_mask: Optional[np.ndarray] = None
        self.prev_frame_small: Optional[np.ndarray] = None

    def reset(self) -> None:
        self.tracks.clear()
        self.next_track_id = 0
        self.prev_union_mask = None
        self.prev_frame_small = None

    def _check_scene_cut(self, frame: np.ndarray) -> bool:
        """Reset tracking immediately on hard camera cuts (e.g. wide shot -> celebration close-up)."""
        small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32)
        is_cut = False
        if self.prev_frame_small is not None:
            diff = float(np.mean(np.abs(small - self.prev_frame_small)))
            if diff > 26.0:
                self.tracks.clear()
                self.prev_union_mask = None
                is_cut = True
        self.prev_frame_small = small
        return is_cut

    def _compute_pitch_polygon_mask(self, frame_hsv: np.ndarray) -> np.ndarray:
        """Segment the main green playing field via largest connected component + convex hull (rejects crowd/stewards)."""
        h, w = frame_hsv.shape[:2]
        green = (
            (frame_hsv[:, :, 0] >= 26)
            & (frame_hsv[:, :, 0] <= 90)
            & (frame_hsv[:, :, 1] >= 35)
            & (frame_hsv[:, :, 2] >= 40)
        ).astype(np.uint8) * 255

        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (35, 35))
        closed = cv2.morphologyEx(green, cv2.MORPH_CLOSE, k_close)
        k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
        cleaned = cv2.morphologyEx(closed, cv2.MORPH_OPEN, k_open)

        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
        if num_labels <= 1:
            return np.ones((h, w), dtype=np.uint8) * 255

        largest_label = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        if stats[largest_label, cv2.CC_STAT_AREA] < 0.08 * h * w:
            return np.ones((h, w), dtype=np.uint8) * 255

        pitch = (labels == largest_label).astype(np.uint8) * 255
        contours, _ = cv2.findContours(pitch, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return pitch
        hull = cv2.convexHull(max(contours, key=cv2.contourArea))
        poly = np.zeros((h, w), dtype=np.uint8)
        cv2.drawContours(poly, [hull], -1, 255, thickness=-1)
        return poly

    def _is_on_pitch(self, pitch_mask: np.ndarray, bbox: Tuple[int, int, int, int]) -> bool:
        """Check whether a detection's foot anchor sits inside the pitch polygon (always keep large close-ups)."""
        h, w = pitch_mask.shape[:2]
        x1, y1, x2, y2 = bbox
        bh, bw = max(1, y2 - y1), max(1, x2 - x1)
        if (bw * bh) >= 0.05 * (w * h):
            return True
        fx = min(w - 1, max(0, (x1 + x2) // 2))
        fy = min(h - 1, max(0, y2 - max(2, int(0.05 * bh))))
        return bool(pitch_mask[fy, fx] > 0)

    def _detect(self, frame: np.ndarray) -> List[Tuple[Tuple[int, int, int, int], np.ndarray]]:
        h, w = frame.shape[:2]
        min_area = max(120, int(0.00015 * h * w))
        frame_hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        pitch_mask = self._compute_pitch_polygon_mask(frame_hsv)

        results = self.model.predict(
            source=frame,
            classes=[0],  # person
            conf=self.conf,
            iou=0.55,
            imgsz=self.imgsz,
            device=self.device,
            retina_masks=True,
            verbose=False,
        )

        raw_boxes: List[Tuple[int, int, int, int]] = []
        padded_boxes: List[List[int]] = []
        yolo_masks: List[np.ndarray] = []

        for r in results:
            if r.boxes is None or r.masks is None:
                continue
            boxes_xyxy = r.boxes.xyxy.cpu().numpy()
            masks = r.masks.data.cpu().numpy()
            for i in range(len(boxes_xyxy)):
                x1, y1, x2, y2 = map(int, boxes_xyxy[i])
                if (x2 - x1) * (y2 - y1) < min_area:
                    continue
                if not self._is_on_pitch(pitch_mask, (x1, y1, x2, y2)):
                    continue
                m = masks[i].astype(np.float32)
                if m.shape != (h, w):
                    m = cv2.resize(m, (w, h), interpolation=cv2.INTER_LINEAR)
                if m.max() > 1.0:
                    m /= 255.0
                bh = max(1, y2 - y1)
                raw_boxes.append((x1, y1, x2, y2))
                # Pad top of box by 10% so SAM 2.1 always includes the player's head
                padded_boxes.append([x1, max(0, y1 - int(0.10 * bh)), x2, y2])
                yolo_masks.append(m)

        # Refine with SAM 2.1 for pixel-tight arms/legs/torso, unioned with YOLO's head region
        final_masks = yolo_masks
        if self.sam is not None and padded_boxes:
            sam_results = self.sam.predict(
                source=frame,
                bboxes=padded_boxes,
                device=self.device,
                verbose=False,
            )
            sam_masks_list: List[np.ndarray] = []
            for sr in sam_results:
                if sr.masks is None:
                    continue
                for sm in sr.masks.data.cpu().numpy():
                    smf = sm.astype(np.float32)
                    if smf.shape != (h, w):
                        smf = cv2.resize(smf, (w, h), interpolation=cv2.INTER_LINEAR)
                    sam_masks_list.append(smf)

            if len(sam_masks_list) == len(raw_boxes):
                final_masks = []
                for (x1, y1, x2, y2), ym, sm in zip(raw_boxes, yolo_masks, sam_masks_list):
                    box_area_ratio = ((x2 - x1) * (y2 - y1)) / float(max(1, h * w))
                    if box_area_ratio >= 0.025:
                        # On close-up players, union SAM + YOLO so SAM never leaves jersey/torso holes
                        merged = np.maximum(sm, ym)
                    else:
                        # On wide shots, keep SAM's razor-sharp limbs + YOLO's head/shoulders
                        head_cut = y1 + int(0.28 * max(1, y2 - y1))
                        merged = sm.copy()
                        merged[max(0, y1 - 2) : head_cut, max(0, x1) : min(w, x2)] = np.maximum(
                            merged[max(0, y1 - 2) : head_cut, max(0, x1) : min(w, x2)],
                            ym[max(0, y1 - 2) : head_cut, max(0, x1) : min(w, x2)],
                        )
                    final_masks.append(merged)

        return list(zip(raw_boxes, final_masks))

    def _update_tracks(
        self,
        detections: List[Tuple[Tuple[int, int, int, int], np.ndarray]],
        frame_shape: Tuple[int, int],
    ) -> List[np.ndarray]:
        h, w = frame_shape
        diag = float(np.hypot(h, w))
        max_dist = 0.08 * diag

        active_ids = list(self.tracks.keys())
        assigned_dets = set()
        assigned_tids = set()

        if detections and active_ids:
            cost = np.ones((len(detections), len(active_ids)), dtype=np.float32)
            for i, (bbox, _) in enumerate(detections):
                cx = 0.5 * (bbox[0] + bbox[2])
                cy = 0.5 * (bbox[1] + bbox[3])
                for j, tid in enumerate(active_ids):
                    tr = self.tracks[tid]
                    px = tr.centroid[0] + tr.velocity[0]
                    py = tr.centroid[1] + tr.velocity[1]
                    dist = float(np.hypot(cx - px, cy - py))
                    if dist > max_dist:
                        continue
                    iou_score = _iou(bbox, tr.bbox)
                    dist_sim = 1.0 - (dist / max_dist)
                    sim = 0.55 * iou_score + 0.45 * dist_sim
                    cost[i, j] = 1.0 - sim

            rows, cols = linear_sum_assignment(cost)
            for r_i, c_i in zip(rows, cols):
                if cost[r_i, c_i] < 0.78:
                    bbox, mask = detections[r_i]
                    tid = active_ids[c_i]
                    tr = self.tracks[tid]
                    new_c = (0.5 * (bbox[0] + bbox[2]), 0.5 * (bbox[1] + bbox[3]))
                    vx = new_c[0] - tr.centroid[0]
                    vy = new_c[1] - tr.centroid[1]
                    tr.velocity = (0.7 * tr.velocity[0] + 0.3 * vx, 0.7 * tr.velocity[1] + 0.3 * vy)
                    tr.bbox = bbox
                    tr.centroid = new_c
                    tr.mask = mask
                    tr.missed_frames = 0
                    assigned_dets.add(r_i)
                    assigned_tids.add(tid)

        # Register new tracks
        for i, (bbox, mask) in enumerate(detections):
            if i in assigned_dets:
                continue
            tid = self.next_track_id
            self.next_track_id += 1
            c = (0.5 * (bbox[0] + bbox[2]), 0.5 * (bbox[1] + bbox[3]))
            self.tracks[tid] = TrackState(track_id=tid, bbox=bbox, centroid=c, mask=mask)
            assigned_tids.add(tid)

        # Propagate missed tracks forward briefly to eliminate flicker
        to_delete = []
        active_masks: List[np.ndarray] = []

        for tid, tr in self.tracks.items():
            if tid not in assigned_tids:
                tr.missed_frames += 1
                if tr.missed_frames > self.max_hold_frames:
                    to_delete.append(tid)
                    continue
                # Shift last known mask by velocity so the player stays covered
                tr.mask = _shift_mask(tr.mask, tr.velocity[0], tr.velocity[1])
                tr.centroid = (tr.centroid[0] + tr.velocity[0], tr.centroid[1] + tr.velocity[1])
                # Slight confidence decay while Coasting
                decay = max(0.55, 1.0 - 0.1 * tr.missed_frames)
                active_masks.append(tr.mask * decay)
            else:
                active_masks.append(tr.mask)

        for tid in to_delete:
            del self.tracks[tid]

        return active_masks

    def _build_union_mask(self, masks: List[np.ndarray], frame_shape: Tuple[int, int]) -> np.ndarray:
        h, w = frame_shape
        union = np.zeros((h, w), dtype=np.float32)
        for m in masks:
            union = np.maximum(union, m)

        # Razor-tight when SAM 2.1 is active (1px dilation only); slightly wider for YOLO-only
        dilate_px = 1 if self.sam is not None else max(3, int(round(0.004 * w)))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (dilate_px * 2 + 1, dilate_px * 2 + 1))
        binary = (union > 0.45).astype(np.uint8)
        dilated = cv2.dilate(binary, kernel, iterations=1).astype(np.float32)

        # Soft natural optical feathering (eliminates harsh pasted-on sticker look)
        feather_k = 7 if self.sam is not None else max(7, (dilate_px * 2 + 1) | 1)
        soft = np.clip(cv2.GaussianBlur(dilated, (feather_k, feather_k), 0) * 1.25, 0.0, 1.0)

        # Light temporal smoothing to dampen single-frame jitter
        if self.prev_union_mask is not None and self.prev_union_mask.shape == soft.shape:
            soft = np.maximum(soft, self.temporal_smooth * self.prev_union_mask)
        self.prev_union_mask = soft
        return np.clip(soft, 0.0, 1.0)

    def _anonymize_frame(
        self,
        frame: np.ndarray,
        player_mask: np.ndarray,
        hud_mask: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        h, w = frame.shape[:2]
        out = frame.astype(np.float32)

        # 1. Apply heavy blur over detected scoreboards / broadcast overlays FIRST
        if hud_mask is not None and hud_mask.max() > 0.01:
            hud_blur_k = max(31, (int(0.05 * w) | 1))
            hud_blurred = cv2.GaussianBlur(frame, (hud_blur_k, hud_blur_k), 0).astype(np.float32)
            h3 = hud_mask[:, :, None]
            out = out * (1.0 - h3) + hud_blurred * h3

        # 2. Composite player masks ON TOP so heads crossing the top HUD band stay cleanly masked
        if player_mask.max() > 0.01:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
            gray_bgr = np.repeat(gray[:, :, None], 3, axis=2)

            if self.style == "frosted_glass":
                # Heavy opaque frosted glass: destroys close-up faces & jersey numbers while keeping sleek look
                tiny_w = max(16, w // 48)
                tiny_h = max(10, h // 48)
                down = cv2.resize(gray_bgr.astype(np.uint8), (tiny_w, tiny_h), interpolation=cv2.INTER_AREA)
                ultra_blur = cv2.resize(down, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
                ultra_blur = cv2.GaussianBlur(ultra_blur, (31, 31), 0)
                frost = np.full_like(out, (152.0, 148.0, 144.0))
                fill = 0.22 * ultra_blur + 0.78 * frost
            elif self.style == "frosted_white":
                # EA FC / Premier League teaser bright frosted-white silhouette
                lum = cv2.GaussianBlur(gray, (7, 7), 0)
                norm = (lum - lum.min()) / max(1.0, (lum.max() - lum.min()))
                bright = 212.0 + norm * 32.0
                fill = np.stack([bright, bright * 0.99, bright * 0.98], axis=2)
            elif self.style == "shaded_silhouette":
                # 3D depth-preserving dark charcoal silhouette (zero kit color, keeps body folds)
                lum = cv2.GaussianBlur(gray, (5, 5), 0)
                norm = (lum - lum.min()) / max(1.0, (lum.max() - lum.min()))
                shaded = 22.0 + norm * 52.0
                fill = np.stack([shaded * 0.96, shaded * 0.98, shaded * 1.04], axis=2)
            elif self.style in ("fine_mosaic", "pixelate"):
                block = max(6, w // 110)
                small = cv2.resize(gray_bgr.astype(np.uint8), (max(1, w // block), max(1, h // block)), interpolation=cv2.INTER_AREA)
                fill = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST).astype(np.float32)
            elif self.style == "blur":
                blur_k = max(41, (int(0.06 * w) | 1))
                fill = cv2.GaussianBlur(gray_bgr, (blur_k, blur_k), 0).astype(np.float32)
            else:  # "silhouette" / solid charcoal
                fill = np.full_like(out, (26.0, 26.0, 28.0))

            m3 = player_mask[:, :, None]
            out = out * (1.0 - m3) + fill * m3

            if self.style == "frosted_white":
                bin_m = (player_mask > 0.5).astype(np.uint8)
                edge = cv2.morphologyEx(bin_m, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)).astype(np.float32)
                e3 = (edge * 0.45)[:, :, None]
                out = out * (1.0 - e3) + np.array((70.0, 75.0, 80.0), dtype=np.float32) * e3

        return np.clip(out, 0, 255).astype(np.uint8)

    def process_file(
        self,
        input_path: str,
        output_path: str,
        max_height: int = 720,
        strip_audio: bool = True,
        crf: int = 24,
        qa_sheet_path: Optional[str] = None,
    ) -> dict:
        self.reset()
        cap = cv2.VideoCapture(input_path)
        if not cap.isOpened():
            raise RuntimeError(f"Could not open input video: {input_path}")

        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)

        # Normalize resolution to <= max_height (even dimensions for H.264)
        if src_h > max_height:
            scale = max_height / float(src_h)
            out_w = int(round(src_w * scale)) & ~1
            out_h = max_height & ~1
        else:
            out_w = src_w & ~1
            out_h = src_h & ~1

        hud_mask = detect_static_hud_mask(input_path) if self.mask_hud else None
        if hud_mask is not None and hud_mask.shape != (out_h, out_w):
            hud_mask = cv2.resize(hud_mask, (out_w, out_h), interpolation=cv2.INTER_LINEAR)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        raw_fd, raw_tmp = tempfile.mkstemp(suffix=".mp4")
        os.close(raw_fd)

        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(raw_tmp, fourcc, fps, (out_w, out_h))
        if not writer.isOpened():
            cap.release()
            os.unlink(raw_tmp)
            raise RuntimeError("Failed to initialize OpenCV VideoWriter")

        # Pick 5 evenly spaced frames for a side-by-side QA contact sheet
        qa_indices = set()
        if qa_sheet_path and total_frames > 0:
            qa_indices = set(np.linspace(0, max(0, total_frames - 1), min(5, total_frames), dtype=int).tolist())
        qa_pairs: List[Tuple[np.ndarray, np.ndarray]] = []
        empty_mask_frames = 0

        frame_idx = 0
        try:
            if self.use_sam3:
                from ultralytics.models.sam import SAM3VideoSemanticPredictor

                overrides = dict(
                    conf=self.conf,
                    task="segment",
                    mode="predict",
                    imgsz=1024,
                    model=self.sam3_model,
                    device=self.device,
                    verbose=False,
                    save=False,
                )
                sam3_pred = SAM3VideoSemanticPredictor(overrides=overrides)
                stream = sam3_pred(source=input_path, text=["soccer player", "goalkeeper", "referee"], stream=True)
                for res in stream:
                    frame = res.orig_img
                    if frame.shape[1] != out_w or frame.shape[0] != out_h:
                        frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_AREA)
                    masks_list: List[np.ndarray] = []
                    if res.masks is not None:
                        for m in res.masks.data.cpu().numpy():
                            mf = m.astype(np.float32)
                            if mf.shape != (out_h, out_w):
                                mf = cv2.resize(mf, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
                            masks_list.append(mf)
                    union_mask = self._build_union_mask(masks_list, (out_h, out_w))
                    if union_mask.max() < 0.05:
                        empty_mask_frames += 1
                    processed = self._anonymize_frame(frame, union_mask, hud_mask)
                    writer.write(processed)
                    if frame_idx in qa_indices:
                        qa_pairs.append((frame.copy(), processed.copy()))
                    frame_idx += 1
                    if frame_idx % 30 == 0 or frame_idx == total_frames:
                        print(f"  [{frame_idx}/{total_frames or '?'}] sam3_masks={len(masks_list)}")
            else:
                while True:
                    ok, frame = cap.read()
                    if not ok:
                        break
                    if frame.shape[1] != out_w or frame.shape[0] != out_h:
                        frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_AREA)

                    self._check_scene_cut(frame)
                    detections = self._detect(frame)
                    masks = self._update_tracks(detections, (out_h, out_w))
                    union_mask = self._build_union_mask(masks, (out_h, out_w))
                    if union_mask.max() < 0.05:
                        empty_mask_frames += 1

                    processed = self._anonymize_frame(frame, union_mask, hud_mask)
                    writer.write(processed)

                    if frame_idx in qa_indices:
                        qa_pairs.append((frame.copy(), processed.copy()))

                    frame_idx += 1
                    if frame_idx % 30 == 0 or frame_idx == total_frames:
                        print(f"  [{frame_idx}/{total_frames or '?'}] active_tracks={len(self.tracks)}")
        finally:
            cap.release()
            writer.release()

        if qa_sheet_path and qa_pairs:
            save_qa_contact_sheet(qa_pairs, qa_sheet_path)

        # Re-encode with ffmpeg for browser compatibility, tiny size, and instant seeking
        reencode_for_web(
            input_path=raw_tmp,
            output_path=output_path,
            audio_source=None if strip_audio else input_path,
            crf=crf,
        )
        os.unlink(raw_tmp)

        size_mb = os.path.getsize(output_path) / (1024 * 1024)
        duration_sec = round(frame_idx / max(fps, 1.0), 2)
        empty_ratio = round(empty_mask_frames / max(frame_idx, 1), 3)

        warnings: List[str] = []
        if duration_sec < 2.5 or duration_sec > 20.0:
            warnings.append(f"Unusual clip duration ({duration_sec}s; ideal is 3-15s)")
        if empty_ratio > 0.15:
            warnings.append(f"No players detected on {int(empty_ratio * 100)}% of frames")
        if self.mask_hud and hud_mask is None:
            warnings.append("No static scoreboard/HUD detected (verify manually on QA sheet)")

        return {
            "frames": frame_idx,
            "fps": fps,
            "duration_sec": duration_sec,
            "width": out_w,
            "height": out_h,
            "hud_masked": hud_mask is not None,
            "empty_mask_ratio": empty_ratio,
            "output_size_mb": round(size_mb, 2),
            "qa_sheet": qa_sheet_path if qa_pairs else None,
            "warnings": warnings,
        }


def save_qa_contact_sheet(pairs: List[Tuple[np.ndarray, np.ndarray]], out_path: str, thumb_width: int = 420) -> None:
    """Save a vertical side-by-side PNG (Original left | Blurred right) for 5-second visual QA."""
    rows = []
    for orig, blur in pairs:
        h, w = orig.shape[:2]
        thumb_h = max(1, int(round(h * (thumb_width / float(w)))))
        left = cv2.resize(orig, (thumb_width, thumb_h), interpolation=cv2.INTER_AREA)
        right = cv2.resize(blur, (thumb_width, thumb_h), interpolation=cv2.INTER_AREA)
        cv2.putText(left, "ORIGINAL", (10, thumb_h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 255), 2)
        cv2.putText(right, "BLURRED", (10, thumb_h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 0), 2)
        divider = np.full((thumb_h, 4, 3), 255, dtype=np.uint8)
        rows.append(np.hstack([left, divider, right]))

    sheet = np.vstack(rows)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    cv2.imwrite(out_path, sheet)


def reencode_for_web(
    input_path: str,
    output_path: str,
    audio_source: Optional[str] = None,
    crf: int = 24,
    max_height: Optional[int] = None,
) -> None:
    """Re-encode video to H.264 + yuv420p + faststart using ffmpeg if available."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("  [warn] ffmpeg not found in PATH — copying raw mp4v output (install ffmpeg for 10x smaller files).")
        shutil.copy2(input_path, output_path)
        return

    cmd = [ffmpeg_bin, "-y", "-i", input_path]
    if audio_source:
        cmd += ["-i", audio_source, "-map", "0:v:0", "-map", "1:a?", "-c:a", "aac", "-b:a", "96k"]
    else:
        cmd += ["-an"]

    if max_height:
        cmd += ["-vf", f"scale=-2:'min({max_height},ih)'"]

    cmd += [
        "-c:v", "libx264",
        "-crf", str(crf),
        "-preset", "slow",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        output_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def main() -> None:
    parser = argparse.ArgumentParser(description="Goaldle v2 CV video blurring pipeline")
    parser.add_argument("input", help="Input video path (.mp4)")
    parser.add_argument("output", help="Output blurred video path (.mp4)")
    parser.add_argument("--model", default="yolo26x-seg.pt", help="YOLO segmentation model (default: yolo26x-seg.pt)")
    parser.add_argument("--sam3", action="store_true", help="Use Meta SAM 3 VideoSemanticPredictor (requires HF sam3 weights)")
    parser.add_argument(
        "--style",
        choices=["frosted_glass", "frosted_white", "shaded_silhouette", "fine_mosaic", "silhouette", "pixelate", "blur"],
        default="frosted_glass",
    )
    parser.add_argument("--conf", type=float, default=0.18, help="Detection confidence threshold")
    parser.add_argument("--imgsz", type=int, default=1280, help="Inference image size")
    parser.add_argument("--max-height", type=int, default=720, help="Max output video height")
    parser.add_argument("--crf", type=int, default=24, help="ffmpeg H.264 CRF quality (lower=higher quality)")
    parser.add_argument("--keep-audio", action="store_true", help="Keep original audio instead of stripping commentary")
    parser.add_argument("--no-hud-mask", action="store_true", help="Disable automatic scoreboard/HUD masking")
    args = parser.parse_args()

    pipeline = GoaldleBlurPipeline(
        model_name=args.model,
        use_sam3=args.sam3,
        conf=args.conf,
        imgsz=args.imgsz,
        style=args.style,
        mask_hud=not args.no_hud_mask,
    )
    info = pipeline.process_file(
        input_path=args.input,
        output_path=args.output,
        max_height=args.max_height,
        strip_audio=not args.keep_audio,
        crf=args.crf,
    )
    print(f"Done: {args.output} ({info})")


if __name__ == "__main__":
    main()
