"""Operation kinds recorded in receipts and echoed as ``operation_kind`` (docs/API.md section 3).

A kind names what an operation ID was used for: the same command sent through the JSON API and
the browser catalog must use the same kind, so a retry through either one replays the receipt.
Confirmed actions use ``videx_contracts.api.previews.ACTION_KINDS``.
"""

VIDEO_CREATE = "video.create.v1"
VIDEO_EDIT = "video.edit.v1"
VIDEO_DELETE = "video.delete.v1"

FILE_CREATE = "file.create.v1"
FILE_EDIT = "file.edit.v1"
FILE_DELETE = "file.delete.v1"
FILE_FILENAMES_ADD = "file.filenames.add.v1"
FILE_ASSESSMENT_SET = "file.assessment.set.v1"
FILE_DETECTION_DISMISS = "file.detection.dismiss.v1"

FILE_ORIGIN_ATTACH = "file.origin.attach.v1"
FILE_ORIGIN_EDIT = "file.origin.edit.v1"
FILE_ORIGIN_CORRECT = "file.origin.correct.v1"
FILE_ORIGIN_REMOVE = "file.origin.remove.v1"
FILE_ORIGIN_FILENAMES = "file.origin.filenames.v1"

COLLECTION_SAVE = "collection.save.v1"
RENAME_REPORT = "file.rename.report.v1"

# Browser-only commands that change several records at once (services/bulk.py).
WEB_ASSIGN_NEW_VIDEO = "web.file.assign_new_video.v1"
WEB_FILES_BULK = "web.files.bulk.v1"
WEB_KEEP_ONE = "web.video.keep_one.v1"
WEB_ASSIGN_DECIDE = "web.file.assign_decide.v1"
# Browser-only: the warning shown with every file from an origin (services/origins.py).
WEB_ORIGIN_WARNING = "web.origin.warning.v1"
# Browser-only: the phrases left out when names are compared (services/ignored_phrases.py).
WEB_IGNORED_PHRASE_ADD = "web.ignored_phrase.add.v1"
WEB_IGNORED_PHRASE_REMOVE = "web.ignored_phrase.remove.v1"
