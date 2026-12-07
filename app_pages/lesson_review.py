import tempfile
import subprocess
import shutil
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

from app_core import LESSONS, REFERENCE_BENCHMARK_DIR, load_technique_data, local_reference_videos
from app_state import save_review_session
from ui import inject_app_styles

inject_app_styles()

try:
    import cv2
    cv2_import_error = None
except (ImportError, ModuleNotFoundError) as exc:
    # Hosted environments may have an incompatible optional OpenCV build.
    # The app can still run in preview mode without computer-vision analysis.
    cv2 = None
    cv2_import_error = repr(exc)


MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_UPLOAD_SECONDS = 60


@st.cache_data(show_spinner=False, max_entries=4)
def make_slow_motion_video(video_path: str) -> str:
    """Create a 0.5x copy of the already-annotated feedback video."""
    source = Path(video_path)
    output = source.with_name(f"{source.stem}_slow.mp4")
    if output.exists():
        return str(output)
    try:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        subprocess.run(
            [ffmpeg, "-y", "-i", str(source), "-filter:v", "setpts=2*PTS", "-an", str(output)],
            check=True,
            capture_output=True,
        )
    except (ImportError, OSError, subprocess.CalledProcessError):
        return str(source)
    return str(output)


def key_moments(technique: pd.DataFrame | None) -> dict[str, float]:
    """Return useful seek points from the measured timeline."""
    if technique is None or technique.empty or "timestamp_seconds" not in technique.columns:
        return {"Start": 0.0, "Deepest point": 0.0, "Return": 0.0}
    timestamps = technique["timestamp_seconds"].astype(float)
    start = float(timestamps.min())
    if "plie_depth_angle" in technique.columns:
        index = technique["plie_depth_angle"].idxmin()
    elif "supporting_hip_offset_ratio" in technique.columns:
        index = technique["supporting_hip_offset_ratio"].idxmin()
    else:
        metric = next((column for column in technique.columns if column != "timestamp_seconds"), None)
        index = technique[metric].idxmax() if metric else technique.index[0]
    deepest = float(technique.loc[index, "timestamp_seconds"])
    duration = float(timestamps.max())
    return {"Start": start, "Deepest point": deepest, "Return": max(deepest, min(duration, deepest + max(.5, (duration - deepest) * .45)))}


def session_metric_snapshot(lesson: dict[str, object], camera_view: str, technique: pd.DataFrame | None) -> dict[str, float]:
    """Keep only comparable, human-readable measures for progress tracking."""
    if technique is None or technique.empty:
        return {}
    if lesson.get("analysis") == "plie" and camera_view == "Front":
        return {"knee_offset": float((technique["left_knee_to_toe_offset"].mean() + technique["right_knee_to_toe_offset"].mean()) / 2)}
    if lesson.get("analysis") == "plie" and camera_view == "Side":
        return {"torso_lean_degrees": float(technique["torso_lean_degrees"].mean()), "plie_depth_angle": float(technique["plie_depth_angle"].mean())}
    if lesson.get("analysis") == "tendu":
        return {"foot_deviation_degrees": float((technique["left_foot_alignment_deviation_degrees"].mean() + technique["right_foot_alignment_deviation_degrees"].mean()) / 2)}
    if lesson.get("analysis") == "arabesque" and "supporting_hip_offset_ratio" in technique.columns:
        metrics = {"supporting_hip_offset_ratio": float(technique["supporting_hip_offset_ratio"].mean())}
        for column in ("working_leg_straightness_degrees", "torso_lean_degrees", "shoulder_hip_offset_ratio", "standing_foot_line_degrees"):
            if column in technique.columns:
                metrics[column] = float(technique[column].mean())
        return metrics
    return {}


@st.cache_data(show_spinner=False, max_entries=12)
def load_reference_measurements(slug: str, camera_view: str) -> pd.DataFrame | None:
    """Load persistent reference benchmarks, analyzing each source only once."""
    reference_paths = local_reference_videos(slug, camera_view)
    benchmark_paths = sorted(REFERENCE_BENCHMARK_DIR.glob(f"{slug}_{camera_view.lower()}_*.csv"))
    # Hosted deployments may contain the compact benchmark CSVs but not the
    # original reference videos, which are too large to ship with the app.
    if not reference_paths and benchmark_paths:
        benchmark_frames = [load_technique_data(path) for path in benchmark_paths]
        usable_frames = [frame for frame in benchmark_frames if frame is not None and not frame.empty]
        return pd.concat(usable_frames, ignore_index=True) if usable_frames else None
    if not reference_paths:
        return None
    measurements: list[pd.DataFrame] = []
    REFERENCE_BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)
    try:
        for reference_index, reference_path in enumerate(reference_paths, start=1):
            benchmark_path = REFERENCE_BENCHMARK_DIR / f"{slug}_{camera_view.lower()}_{reference_index}.csv"
            benchmark_is_current = benchmark_path.exists() and benchmark_path.stat().st_mtime >= reference_path.stat().st_mtime
            if benchmark_is_current:
                reference_data = load_technique_data(benchmark_path)
            else:
                work_dir = Path(tempfile.mkdtemp(prefix="dance_coach_reference_"))
                results_dir = work_dir / "results"
                if slug == "tendu_front_alignment":
                    from src.analyze_turnout_proxy import analyze as analyze_tendu

                    technique_path, _ = analyze_tendu(reference_path, results_dir, frame_stride=2)
                elif slug == "arabesque_reference":
                    from src.analyze_arabesque import analyze_video as analyze_arabesque

                    analyze_arabesque(reference_path, results_dir)
                    technique_path = results_dir / "technique_results.csv"
                else:
                    from src.analyze_technique import analyze_video

                    technique_path, _ = analyze_video(reference_path, results_dir, frame_stride=2)
                shutil.copy2(technique_path, benchmark_path)
                reference_data = load_technique_data(benchmark_path)
            if reference_data is not None and not reference_data.empty:
                measurements.append(reference_data)
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    return pd.concat(measurements, ignore_index=True) if measurements else None


def compare_with_reference(lesson: dict[str, object], camera_view: str, technique: pd.DataFrame | None) -> dict[str, float] | None:
    """Return user-minus-reference deltas without exposing the reference clips."""
    reference = load_reference_measurements(lesson["slug"], camera_view)
    if reference is None or technique is None or technique.empty:
        return None
    if lesson.get("analysis") == "plie" and camera_view == "Front":
        user_value = (technique["left_knee_to_toe_offset"].mean() + technique["right_knee_to_toe_offset"].mean()) / 2
        reference_value = (reference["left_knee_to_toe_offset"].mean() + reference["right_knee_to_toe_offset"].mean()) / 2
        return {"metric": "average knee offset", "user": float(user_value), "reference": float(reference_value), "difference": float(user_value - reference_value)}
    if lesson.get("analysis") == "plie" and camera_view == "Side":
        user_value = float(technique["torso_lean_degrees"].mean())
        reference_value = float(reference["torso_lean_degrees"].mean())
        return {"metric": "average torso lean", "user": user_value, "reference": reference_value, "difference": user_value - reference_value}
    if lesson.get("analysis") == "tendu":
        user_value = (technique["left_foot_alignment_deviation_degrees"].mean() + technique["right_foot_alignment_deviation_degrees"].mean()) / 2
        reference_value = (reference["left_foot_alignment_deviation_degrees"].mean() + reference["right_foot_alignment_deviation_degrees"].mean()) / 2
        return {"metric": "average foot deviation", "user": float(user_value), "reference": float(reference_value), "difference": float(user_value - reference_value)}
    if lesson.get("analysis") == "arabesque" and "supporting_hip_offset_ratio" in technique.columns and "supporting_hip_offset_ratio" in reference.columns:
        comparison = {"metric": "arabesque alignment"}
        comparable_columns = (
            "supporting_hip_offset_ratio",
            "working_leg_straightness_degrees",
            "torso_lean_degrees",
            "shoulder_hip_offset_ratio",
            "standing_foot_line_degrees",
        )
        for column in comparable_columns:
            if column in technique.columns and column in reference.columns:
                user_value = float(technique[column].mean())
                reference_value = float(reference[column].mean())
                comparison[f"{column}_user"] = user_value
                comparison[f"{column}_reference"] = reference_value
                comparison[f"{column}_difference"] = user_value - reference_value
        return comparison if len(comparison) > 1 else None
    return None


def video_metadata(video_bytes: bytes, filename: str) -> tuple[float, int, int] | None:
    """Return duration, width, and height for an uploaded clip."""
    if cv2 is None:
        return None
    suffix = Path(filename).suffix.lower() or ".mp4"
    with tempfile.NamedTemporaryFile(suffix=suffix) as temporary_file:
        temporary_file.write(video_bytes)
        temporary_file.flush()
        capture = cv2.VideoCapture(temporary_file.name)
        if not capture.isOpened():
            return None
        fps = capture.get(cv2.CAP_PROP_FPS) or 0
        frames = capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        capture.release()
    duration = frames / fps if fps else 0
    return duration, width, height


def fallback_uploaded_video(video_bytes: bytes, filename: str, prefix: str) -> dict[str, str]:
    """Keep the upload available without pretending it has been analyzed.

    The original upload is intentionally *not* returned as ``feedback``. A
    feedback video must be rendered by ``render_feedback_video.render`` so the
    green landmark skeleton and alignment line are permanently encoded into
    every displayed/downloaded video.
    """
    work_dir = Path(tempfile.mkdtemp(prefix=prefix))
    suffix = Path(filename).suffix.lower() or ".mp4"
    input_path = work_dir / f"uploaded_video{suffix}"
    input_path.write_bytes(video_bytes)
    return {
        "input": str(input_path),
        "feedback": "",
        "annotated": str(work_dir / "annotated_sample.jpg"),
        "technique": str(work_dir / "technique_results.csv"),
        "fallback": "true",
    }


def require_annotated_feedback(video_path: Path) -> Path:
    """Return only a real rendered feedback video, never the raw upload."""
    if not video_path.exists() or video_path.stat().st_size < 10_000:
        raise RuntimeError("The analyzer did not produce an annotated feedback video.")
    return video_path


def process_arabesque_subprocess(video_bytes: bytes, filename: str) -> dict[str, str]:
    """Run arabesque analysis in a clean Python process for the live app."""
    work_dir = Path(tempfile.mkdtemp(prefix="dance_coach_arabesque_subprocess_"))
    suffix = Path(filename).suffix.lower() or ".mp4"
    input_path = work_dir / f"uploaded_video{suffix}"
    results_dir = work_dir / "results"
    input_path.write_bytes(video_bytes)
    commands = [
        [sys.executable, "src/analyze_arabesque.py", str(input_path), "--output-dir", str(results_dir)],
        [
            sys.executable,
            "src/render_feedback_video.py",
            str(input_path),
            "--output-dir",
            str(results_dir),
            "--threshold",
            "0.12",
            "--analysis",
            "hip_alignment",
            "--annotations",
            str(work_dir / "no_annotations.json"),
        ],
    ]
    for command in commands:
        completed = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        if completed.returncode != 0:
            details = (completed.stderr or completed.stdout or "Analyzer subprocess failed").strip().splitlines()[-1]
            raise RuntimeError(details)
    feedback_path = results_dir / "feedback_video.mp4"
    return {
        "input": str(input_path),
        "feedback": str(require_annotated_feedback(feedback_path)),
        "annotated": str(results_dir / "annotated_sample.jpg"),
        "technique": str(results_dir / "technique_results.csv"),
    }


def process_uploaded_video(video_bytes: bytes, filename: str, camera_view: str) -> dict[str, str]:
    """Analyze and render one uploaded demi-plié clip."""
    if cv2 is None:
        raise RuntimeError(f"OpenCV is unavailable in the live analyzer process: {cv2_import_error}")
    try:
        from src.analyze_technique import analyze_video
        from src.render_feedback_video import render
    except ModuleNotFoundError as exc:
        raise RuntimeError(f"Analyzer dependency is unavailable: {exc}") from exc
    work_dir = Path(tempfile.mkdtemp(prefix="dance_coach_"))
    suffix = Path(filename).suffix.lower() or ".mp4"
    input_path = work_dir / f"uploaded_video{suffix}"
    results_dir = work_dir / "results"
    input_path.write_bytes(video_bytes)
    technique_path, annotated_path = analyze_video(input_path, results_dir, frame_stride=2)
    feedback_path = render(
        input_path,
        results_dir,
        threshold=10 if camera_view == "Side" else 0.35,
        analysis="plie_side" if camera_view == "Side" else "plie",
        annotations_path=work_dir / "no_annotations.json",
        frame_stride=2,
    )
    return {
        "input": str(input_path),
        "feedback": str(require_annotated_feedback(feedback_path)),
        "annotated": str(annotated_path),
        "technique": str(technique_path),
    }


def process_uploaded_tendu(video_bytes: bytes, filename: str, camera_view: str) -> dict[str, str]:
    """Analyze and render one uploaded front-view tendu clip."""
    if cv2 is None:
        raise RuntimeError(f"OpenCV is unavailable in the live analyzer process: {cv2_import_error}")
    try:
        from src.analyze_turnout_proxy import analyze as analyze_tendu
        from src.render_feedback_video import render
    except ModuleNotFoundError as exc:
        raise RuntimeError(f"Analyzer dependency is unavailable: {exc}") from exc
    work_dir = Path(tempfile.mkdtemp(prefix="dance_coach_tendu_"))
    suffix = Path(filename).suffix.lower() or ".mp4"
    input_path = work_dir / f"uploaded_video{suffix}"
    results_dir = work_dir / "results"
    input_path.write_bytes(video_bytes)
    technique_path, annotated_path = analyze_tendu(input_path, results_dir, frame_stride=2)
    feedback_path = render(
        input_path,
        results_dir,
        threshold=55 if camera_view == "Side" else 45,
        analysis="tendu",
        annotations_path=work_dir / "no_annotations.json",
        frame_stride=2,
    )
    return {
        "input": str(input_path),
        "feedback": str(require_annotated_feedback(feedback_path)),
        "annotated": str(annotated_path),
        "technique": str(technique_path),
    }


def process_uploaded_arabesque(video_bytes: bytes, filename: str, camera_view: str) -> dict[str, str]:
    """Analyze and render one uploaded arabesque clip."""
    if cv2 is None:
        return process_arabesque_subprocess(video_bytes, filename)
    try:
        from src.analyze_arabesque import analyze_video as analyze_arabesque
        from src.render_feedback_video import render
    except ModuleNotFoundError as exc:
        raise RuntimeError(f"Analyzer dependency is unavailable: {exc}") from exc
    work_dir = Path(tempfile.mkdtemp(prefix="dance_coach_arabesque_"))
    suffix = Path(filename).suffix.lower() or ".mp4"
    input_path = work_dir / f"uploaded_video{suffix}"
    results_dir = work_dir / "results"
    input_path.write_bytes(video_bytes)
    analyze_arabesque(input_path, results_dir)
    feedback_path = render(
        input_path,
        results_dir,
        threshold=0.12,
        analysis="hip_alignment",
        annotations_path=work_dir / "no_annotations.json",
        frame_stride=2,
    )
    return {
        "input": str(input_path),
        "feedback": str(require_annotated_feedback(feedback_path)),
        "annotated": str(results_dir / "annotated_sample.jpg"),
        "technique": str(results_dir / "technique_results.csv"),
    }


def dynamic_feedback(lesson: dict[str, object], camera_view: str, technique: pd.DataFrame | None) -> tuple[str, str]:
    """Turn measured clip values into one concise, step-specific cue."""
    if technique is None or technique.empty:
        return "Feedback is unavailable", "The clip could not be tracked reliably."
    analysis = lesson.get("analysis")
    if analysis == "plie" and camera_view == "Front":
        left = float(technique["left_knee_to_toe_offset"].mean())
        right = float(technique["right_knee_to_toe_offset"].mean())
        if max(left, right) > 0.35:
            return "Knee tracking", "Reduce the turnout slightly and let both knees follow the direction of the toes."
        return "Knee tracking", "Your knees stay over the toes in this clip. Keep the same foot pressure as you rise."
    if analysis == "plie" and camera_view == "Side":
        torso = float(technique["torso_lean_degrees"].mean())
        depth = float(technique["plie_depth_angle"].mean())
        if torso > 8:
            return "Torso and depth", "Keep the ribs over the hips as you lower. Build depth only while the torso stays tall."
        if depth > 170:
            return "Torso and depth", "Your torso stays organized. Try a little more plié depth without losing the same alignment."
        return "Torso and depth", "Your torso stays organized through the bend. Repeat the same controlled depth."
    if analysis == "tendu":
        deviation = float((technique["left_foot_alignment_deviation_degrees"].mean() + technique["right_foot_alignment_deviation_degrees"].mean()) / 2)
        if deviation > 8:
            return "Foot line", "Brush through the floor and finish through the toes without letting the ankle roll."
        return "Foot line", "Your foot line stays consistent in this clip. Keep brushing through the floor on the return."
    if analysis == "arabesque":
        if "arabesque_detected" in technique.columns:
            arabesque_frames = technique[technique["arabesque_detected"].fillna(0).astype(bool)]
            if arabesque_frames.empty:
                return "Arabesque not detected", "Raise one leg behind you and extend it before repeating the clip."
            technique = arabesque_frames
        hip = float(technique.get("supporting_hip_offset_ratio", pd.Series([0.0])).mean())
        if hip > 0.12:
            return "Supporting hip", "Lower the working leg slightly and keep the supporting hip over the standing foot."
        if hip < 0.04:
            return "Supporting hip", "Your supporting hip stays close to the standing foot. Keep that placement as the leg lengthens."
        return "Supporting hip", "Keep the supporting hip over the standing foot as you build the working-leg line."
    return str(lesson["focus"]), "Repeat the step and keep the same camera setup."


# Focused live-demo layout: upload, pink processing bar, then videos and feedback.
st.title("Technique feedback")
selected_lesson = st.selectbox("Choose a step", list(LESSONS), index=0)
lesson = LESSONS[selected_lesson]
camera_view = st.selectbox("Camera angle", ["Front", "Side"])
uploaded_file = st.file_uploader("Upload a short video", type=["mp4", "mov", "m4v"])
st.markdown('<div class="upload-meta">MP4, MOV, or M4V · up to 60 seconds · full body visible</div>', unsafe_allow_html=True)

if uploaded_file is None:
    st.stop()

video_bytes = uploaded_file.getvalue()
if len(video_bytes) > MAX_UPLOAD_BYTES:
    st.error("This video is larger than 100 MB.")
    st.stop()
metadata = video_metadata(video_bytes, uploaded_file.name)
if metadata is None and cv2 is not None:
    st.error("We could not read this video. Try exporting it as MP4 or MOV.")
    st.stop()
if metadata is not None:
    duration, width, height = metadata
    if duration <= 0 or duration > MAX_UPLOAD_SECONDS:
        st.error("Please upload a clip between 1 and 60 seconds long.")
        st.stop()
    if width < 320 or height < 320:
        st.error("This video is too small to analyze reliably.")
        st.stop()

progress_slot = st.empty()

def show_progress(percent: int, label: str) -> None:
    progress_slot.markdown(
        f'<div class="feedback-progress"><div style="width:{percent}%"></div></div><div class="feedback-progress-label">{label}</div>',
        unsafe_allow_html=True,
    )

show_progress(8, "Preparing video…")
try:
    show_progress(18, "Tracking body landmarks…")
    if lesson.get("analysis") == "tendu":
        processed = process_uploaded_tendu(video_bytes, uploaded_file.name, camera_view)
    elif lesson.get("analysis") == "arabesque":
        processed = process_uploaded_arabesque(video_bytes, uploaded_file.name, camera_view)
    else:
        processed = process_uploaded_video(video_bytes, uploaded_file.name, camera_view)
    show_progress(92, "Rendering feedback video…")
except (ImportError, ModuleNotFoundError, OSError, RuntimeError, ValueError) as exc:
    show_progress(100, "Analysis failed")
    st.error(f"The video could not be analyzed: {exc}")
    st.stop()

technique_path = Path(processed["technique"])
technique = load_technique_data(technique_path)
feedback_title, feedback_text = dynamic_feedback(lesson, camera_view, technique)
video_path = Path(processed["feedback"]) if processed.get("feedback") else None
show_progress(100, "Feedback video ready")
st.subheader("Video analysis")
video_col, feedback_col = st.columns([1.55, 1], gap="large")
with video_col:
    st.subheader("Your video")
    if video_path is not None and video_path.exists():
        st.video(str(video_path))
        st.caption("Analyzed video with tracking overlay")
    else:
        st.video(video_bytes)
        st.caption("Uploaded video")
with feedback_col:
    st.subheader(f"Feedback on your {selected_lesson}")
    st.markdown(f"### {feedback_title}")
    st.write(feedback_text)
st.stop()


st.title("Ballet technique feedback")
st.markdown('<p class="lede">Upload a short clip, select the camera angle, and receive feedback.</p>', unsafe_allow_html=True)

selected_lesson = st.selectbox("Choose a step", list(LESSONS), index=0)
lesson = LESSONS[selected_lesson]

if lesson.get("analysis") in ("plie", "tendu", "arabesque"):
    camera_view = st.selectbox(
        "Camera angle",
        ["Front", "Side"],
        help="Choose the view that matches your recording. The app uses different practice cues for each angle.",
    )
    with st.expander("Recording tips", expanded=False):
        st.markdown(
            "- Record one dancer for 5–60 seconds.\n"
            "- Keep the camera stationary and show your full body, including both feet.\n"
            "- Use good lighting and avoid people crossing in front of you.\n"
            "- Choose the angle that matches where your camera is placed."
        )
    uploaded_file = st.file_uploader(
        "Upload a short video",
        type=["mp4", "mov", "m4v"],
        help="Use one dancer, a stationary camera, and keep your full body visible.",
    )
    st.markdown('<div class="upload-meta">MP4, MOV, or M4V · up to 60 seconds · full body visible</div>', unsafe_allow_html=True)
    if uploaded_file is None:
        with st.container(border=True):
            st.subheader("Upload a clip to begin")
            st.write("Upload a clip to begin.")
        st.stop()

    if uploaded_file is not None:
        video_bytes = uploaded_file.getvalue()
        if len(video_bytes) > MAX_UPLOAD_BYTES:
            st.error("This video is larger than 100 MB. Please upload a shorter clip or compress it first.")
            st.stop()
        metadata = video_metadata(video_bytes, uploaded_file.name)
        if metadata is None and cv2 is not None:
            st.error("We could not read this video. Try exporting it as MP4 or MOV and upload it again.")
            st.stop()
        if metadata is None:
            st.caption("Ready to review · hosted preview mode")
        else:
            duration, width, height = metadata
            if duration <= 0:
                st.error("We could not determine the video duration. Please try another clip.")
                st.stop()
            if duration > MAX_UPLOAD_SECONDS:
                st.error(f"This clip is {duration:.1f} seconds long. Please upload a clip no longer than 60 seconds.")
                st.stop()
            if width < 320 or height < 320:
                st.error("This video is too small to analyze reliably. Please use a higher-resolution recording.")
                st.stop()
            st.caption(f"Ready to analyze · {duration:.1f} seconds · {width}×{height}")
        loading_label = "Analyzing tendu" if lesson.get("analysis") == "tendu" else f"Analyzing your {selected_lesson.lower()}..."
        progress_bar = st.progress(8, text="Preparing your video…")
        st.caption("Usually about 20–60 seconds, depending on clip length.")
        try:
            progress_bar.progress(18, text="Tracking body landmarks…")
            if lesson.get("analysis") == "tendu":
                processed = process_uploaded_tendu(video_bytes, uploaded_file.name, camera_view)
            elif lesson.get("analysis") == "arabesque":
                processed = process_uploaded_arabesque(video_bytes, uploaded_file.name, camera_view)
            else:
                processed = process_uploaded_video(video_bytes, uploaded_file.name, camera_view)
            progress_bar.progress(92, text="Rendering feedback video…")
            progress_bar.progress(100, text="Feedback video ready")
        except (ImportError, ModuleNotFoundError, OSError, RuntimeError, ValueError) as exc:
            progress_bar.empty()
            st.error("The video was uploaded, but the analysis could not finish.")
            st.info("Try the same clip again after checking that the full body is visible and the camera is stationary.")
            st.caption(f"Analyzer detail: {exc}")
            st.stop()
        video_path = Path(processed["feedback"]) if processed.get("feedback") else None
        annotated_path = Path(processed["annotated"])
        technique_path = Path(processed["technique"])
        hosted_preview = processed.get("fallback") == "true"

technique = load_technique_data(technique_path)
if lesson.get("analysis") == "arabesque":
    with st.spinner("Preparing your Arabesque feedback..."):
        try:
            reference_comparison = compare_with_reference(lesson, camera_view, technique)
        except (KeyError, OSError, RuntimeError, ValueError):
            # Never hide the dancer's own analysis if a reference asset is unavailable.
            reference_comparison = None
else:
    reference_comparison = None
pose_quality = None
if technique is not None and not technique.empty:
    total_frames = len(pd.read_csv(technique_path))
    pose_quality = len(technique) / max(total_frames, 1)

if pose_quality is not None:
    score = round(max(0, min(100, pose_quality * 100)))
    score_label = "Strong tracking" if score >= 80 else "Review conditions" if score >= 60 else "Priority: improve capture"
    score_class = "strong" if score >= 80 else "watch" if score >= 60 else "priority"
else:
    score, score_label, score_class = None, "Hosted preview mode", "watch"

st.markdown('<div class="eyebrow" style="margin-top:2rem">Assessment report</div>', unsafe_allow_html=True)
st.subheader("Your dance correction")
primary_focus = "Stay tall and control the depth" if lesson.get("analysis") == "plie" and camera_view == "Side" else lesson["focus"]
st.markdown('<div class="report-kicker">One focus for this repetition</div>', unsafe_allow_html=True)
st.markdown(f'<h2 style="margin:.35rem 0 .8rem">{primary_focus}</h2>', unsafe_allow_html=True)
st.markdown('<div class="assessment-note">Make one adjustment, then repeat the phrase.</div>', unsafe_allow_html=True)

with st.expander("Video quality", expanded=False):
    if score is None:
        st.caption("Pose tracking quality is unavailable in hosted preview mode.")
    else:
        quality_col, status_col = st.columns(2)
        quality_col.metric("Usable pose frames", f"{len(technique)}/{len(pd.read_csv(technique_path))}")
        status_col.markdown(f'<span class="status-chip {score_class}">{score_label}</span>', unsafe_allow_html=True)
        st.caption("Capture quality only; this is not a technique score.")

video_col, cue_col = st.columns([1.55, 1], gap="large")
with video_col:
    with st.container(border=True):
        st.subheader("Practice video")
        if hosted_preview or video_path is None or not video_path.exists():
            st.error("No analyzed video was created. The app will not show the raw upload as feedback because it has no tracking overlay.")
            st.caption("Please run the analyzer in the full computer-vision environment and upload the clip again.")
        else:
            st.video(str(video_path))
        if lesson.get("analysis") in ("plie", "tendu", "arabesque"):
            cue_name = "knee" if lesson["analysis"] == "plie" and camera_view == "Front" else "posture" if lesson["analysis"] == "plie" else "supporting hip" if lesson["analysis"] == "arabesque" else "foot alignment"
            if not hosted_preview and video_path is not None:
                st.caption(f"Analyzed angle: {camera_view} view · Green lines show the {cue_name} cue.")

    with st.container(border=True):
        st.subheader("Slow-motion overlay review")
        st.caption("Review the annotated movement at half speed.")
        if video_path is None or not video_path.exists():
            st.warning("Slow-motion review is unavailable until an annotated feedback video is created.")
            slow_video_path = None
        else:
            slow_video_path = make_slow_motion_video(str(video_path))
        moments = key_moments(technique)
        moment_name = st.selectbox("Jump to key moment", list(moments), key="key_moment_name")
        max_seek = max(float(moments.get("Return", 0.0)), 0.1)
        scrub_time = st.slider(
            "Scrub timeline",
            min_value=0.0,
            max_value=max_seek,
            value=min(float(moments[moment_name]), max_seek),
            step=0.1,
            format="%.1f s",
            key="scrub_time",
        )
        if slow_video_path is not None:
            st.video(slow_video_path, start_time=int(scrub_time))
            st.caption(f"0.5× playback · starting at {scrub_time:.1f} seconds · green tracking overlays are encoded in the video.")

with cue_col:
    with st.container(border=True):
        st.subheader("Coach's note")
        st.caption(f"{camera_view} view")
        if lesson.get("analysis") == "plie" and camera_view == "Side":
            focus_text = "Stay tall and control the depth"
            detail = "Stay tall through the crown of your head. Keep your ribs over your hips as you lower and rise."
        elif lesson.get("analysis") == "plie":
            focus_text = lesson["focus"]
            detail = "Let your knees travel over your toes. Keep the whole foot on the floor and use only the turnout you can control."
        elif lesson.get("analysis") == "tendu":
            focus_text = lesson["focus"]
            detail = "Brush the floor as you reach. Finish through the heel, ball of the foot, and toes without sickling."
        elif lesson.get("analysis") == "arabesque":
            focus_text = lesson["focus"]
            hip_difference = reference_comparison.get("supporting_hip_offset_ratio_difference") if reference_comparison else None
            leg_difference = reference_comparison.get("working_leg_straightness_degrees_difference") if reference_comparison else None
            torso_difference = reference_comparison.get("torso_lean_degrees_difference") if reference_comparison else None
            if hip_difference is not None and hip_difference > 0.04:
                detail = "Lower the working leg a little. Keep the supporting hip right over the standing foot."
            elif leg_difference is not None and leg_difference < -3:
                detail = "Choose a lower leg height and lengthen through the knee. Keep the torso long instead of arching the lower back."
            elif torso_difference is not None and torso_difference > 4:
                detail = "Keep the shoulders and hips organized. Lift the working leg only as high as you can without collapsing the lower back."
            elif hip_difference is not None and hip_difference < -0.04:
                detail = "Your supporting hip is holding well. Keep it over the standing foot as you build height."
            else:
                detail = "Keep the supporting hip over the standing foot. Choose a leg height you can control."
        elif lesson.get("analysis") == "hip_alignment":
            focus_text = lesson["focus"]
            detail = "As the back leg lengthens, keep the working hip down and close all the way to fifth."
        else:
            focus_text = lesson["focus"]
            detail = "As you bend, keep the front of the ribs stacked over the pelvis."
        if pose_quality is not None and pose_quality >= 0.75:
            st.success("The clip was clear enough to track your full-body pose.")
        else:
            st.warning("Some frames were difficult to track. Treat this correction as tentative and improve the lighting or camera distance next time.")
        st.write(detail)
        st.markdown("#### Next repetition")
        st.write("Repeat once with the same camera setup.")

    if annotated_path.exists():
        with st.container(border=True):
            st.subheader("What the coach tracks")
            st.image(str(annotated_path), width="stretch")
            st.caption("Pose landmarks and the alignment line used for this practice cue.")

st.subheader("Measurements")
if technique is not None and not technique.empty:
    usable_count = len(technique)
    total_count = len(pd.read_csv(technique_path))
    metric_cols = st.columns(2)
    if lesson.get("analysis") == "plie" and camera_view == "Front":
        left_offset = technique["left_knee_to_toe_offset"].mean()
        right_offset = technique["right_knee_to_toe_offset"].mean()
        torso = technique["torso_lean_degrees"].mean()
        metric_cols[0].metric("Left knee offset", f"{left_offset:.2f}")
        metric_cols[1].metric("Right knee offset", f"{right_offset:.2f}")
        st.line_chart(
            technique.set_index("timestamp_seconds")[[
                "left_knee_to_toe_offset",
                "right_knee_to_toe_offset",
                "torso_lean_degrees",
            ]],
            y_label="Camera-dependent proxy",
            x_label="Time (seconds)",
        )
        st.caption(f"Average torso lean: {torso:.1f}°. Knee offsets above roughly 0.35 are front-view practice cues.")
    elif lesson.get("analysis") == "plie" and camera_view == "Side":
        torso = technique["torso_lean_degrees"].mean()
        depth = technique["plie_depth_angle"].mean()
        metric_cols[0].metric("Average torso lean", f"{torso:.1f}°")
        metric_cols[1].metric("Average knee angle", f"{depth:.1f}°")
        st.line_chart(
            technique.set_index("timestamp_seconds")[["torso_lean_degrees", "plie_depth_angle"]],
            y_label="Side-view proxy",
            x_label="Time (seconds)",
        )
        st.caption("Side-view feedback focuses on staying upright and maintaining a controlled plié depth.")
    elif lesson.get("analysis") == "tendu":
        left_alignment = technique["left_foot_alignment_deviation_degrees"].mean()
        right_alignment = technique["right_foot_alignment_deviation_degrees"].mean()
        metric_cols[0].metric("Left foot deviation", f"{left_alignment:.1f}°")
        metric_cols[1].metric("Right foot deviation", f"{right_alignment:.1f}°")
        st.line_chart(
            technique.set_index("timestamp_seconds")[[
                "left_foot_alignment_deviation_degrees",
                "right_foot_alignment_deviation_degrees",
            ]],
            y_label="Foot alignment deviation",
            x_label="Time (seconds)",
        )
        st.caption("Larger deviation is a camera-dependent cue to check for sickling or winging.")
    elif lesson.get("analysis") == "arabesque" and "supporting_hip_offset_ratio" in technique.columns:
        metric_cols[0].metric("Lifted-leg line", f"{technique['working_leg_straightness_degrees'].mean():.0f}°")
        metric_cols[1].metric("Torso lean", f"{technique['torso_lean_degrees'].mean():.1f}°")
        chart_columns = [
            column for column in (
                "supporting_hip_offset_ratio",
                "working_leg_straightness_degrees",
                "torso_lean_degrees",
                "shoulder_hip_offset_ratio",
                "standing_foot_line_degrees",
            )
            if column in technique.columns
        ]
        st.line_chart(technique.set_index("timestamp_seconds")[chart_columns], y_label="Camera-dependent alignment measures", x_label="Time (seconds)")
        st.caption("Camera-dependent alignment measures; not anatomical grades.")
    elif "supporting_hip_offset_ratio" in technique.columns:
        metric_column = "supporting_hip_offset_ratio"
        metric_cols[0].metric("Average hip offset", f"{technique[metric_column].mean():.2f}")
        metric_cols[1].metric("Peak hip offset", f"{technique[metric_column].max():.2f}")
        st.line_chart(technique.set_index("timestamp_seconds")[metric_column], y_label="Hip-to-foot offset ratio", x_label="Time (seconds)")
    else:
        metric_column = "torso_lean_degrees"
        metric_cols[0].metric("Average torso lean", f"{technique[metric_column].mean():.1f}°")
        metric_cols[1].metric("Peak torso lean", f"{technique[metric_column].max():.1f}°")
        st.line_chart(technique.set_index("timestamp_seconds")[metric_column], y_label="Torso lean (degrees)", x_label="Time (seconds)")
else:
    st.info("Technique measurements are not available for this lesson yet.")

with st.container(border=True):
    st.subheader("Save this practice session")
    st.caption("Saved to this session only.")
    session_note = st.text_area("How did it feel?", placeholder="Example: Easier to keep the left knee tracking, but I lost the line near the bottom of the plié.", key="session_note")
    session_feel = st.radio("Overall feel", ["Harder than expected", "About the same", "Clearer than before"], horizontal=True, key="session_feel")
    if st.button("Save to practice log", type="primary", key="save_review_session"):
        save_review_session(
            {
                "date": pd.Timestamp.now(tz="UTC").isoformat(),
                "exercise": selected_lesson,
                "camera_view": camera_view,
                "metrics": session_metric_snapshot(lesson, camera_view, technique),
                "confidence": float(pose_quality or 0.0),
                "cue": focus_text,
                "note": session_note,
                "feel": session_feel,
            }
        )
        st.success("Saved to your private practice log.")

with st.expander("How to use this feedback"):
    st.markdown("- Pause at the red cue.\n- Make one adjustment.\n- Repeat with the same camera setup.")
