from __future__ import annotations

from skyvern.constants import FILE_PARSE_STEP_TIMEOUT_SECONDS

TRANSFER_CHUNK_BYTES = 1024 * 1024
MAX_PARSER_INPUT_BYTES = 512 * 1024 * 1024
MAX_PARSER_OUTPUT_BYTES = 1024**3
MAX_PARSER_TOKENS = 256_000
MAX_PARSER_PDF_PAGES = 50
MAX_PARSER_PDF_MEMORY_BYTES = 1536 * 1024 * 1024
MAX_PARSER_PDF_RESULT_BYTES = 256 * 1024 * 1024
# A PDF can need the time of two steps of the File Parser block: the text, then the pictures of its pages.
MAX_PARSER_TIMEOUT_SECONDS = 2 * FILE_PARSE_STEP_TIMEOUT_SECONDS
# The service sends this metadata key as soon as a pod starts on a file, before it reads the bytes.
TAKEN_METADATA_KEY = "file-parser-taken"
GRPC_OPTIONS = (
    ("grpc.max_send_message_length", 2 * TRANSFER_CHUNK_BYTES),
    ("grpc.max_receive_message_length", 2 * TRANSFER_CHUNK_BYTES),
)
# Pings find a peer that is gone without having closed the connection, also during a long parse without data.
PING_OPTIONS = (
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.http2.ping_timeout_ms", 20_000),
    ("grpc.http2.max_pings_without_data", 0),
)
SERVER_GRPC_OPTIONS = (
    *GRPC_OPTIONS,
    *PING_OPTIONS,
    # A server closes a connection whose client pings more often than this. The default is five minutes.
    ("grpc.http2.min_ping_interval_without_data_ms", 10_000),
)
