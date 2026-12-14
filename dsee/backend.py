"""Public application API. See AUDIO.md for queue, callback and lifetime contracts."""

from .batch import (
    AUDIO_EXTENSIONS,
    BatchProgress,
    BatchReport,
    ItemResult,
    Progress,
    TrackProgress,
    default_slots,
    is_batch_source,
    list_audio_files,
    process_batch,
)
from .export import default_output_path, export_extension
from .media import MediaError, MediaInfo, MediaTools, probe
from .prepare import (
    BITS,
    FACTORS,
    FILE_RATES,
    Advanced,
    Analysis,
    Backend,
    Track,
    output_rate_for_up,
)
from .process import ProcessReport, StageTiming, process_at_rate, process_file

__all__ = [
    "AUDIO_EXTENSIONS", "BITS", "FACTORS", "FILE_RATES", "Advanced", "Analysis", "Backend",
    "BatchProgress", "BatchReport", "ItemResult", "MediaError", "MediaInfo", "MediaTools",
    "ProcessReport", "Progress", "StageTiming", "Track", "TrackProgress", "default_output_path",
    "default_slots", "export_extension", "is_batch_source", "list_audio_files", "output_rate_for_up",
    "probe", "process_at_rate", "process_batch", "process_file",
]
