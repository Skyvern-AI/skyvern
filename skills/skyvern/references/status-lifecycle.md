# Run Status Lifecycle

Typical flow:

1. `created`
2. `queued`
3. `running`
4. terminal status: `completed`, `failed`, `canceled`, `terminated`, or `timed_out`

Additional states:

- `paused` — non-terminal; the run is suspended and can be resumed.

Retries: a workflow with a retry policy can show a terminal status while another attempt is scheduled. A run with `retry_pending: true` is not final: it starts again at `next_attempt_at`. `attempt` is the current attempt number, and `attempts` lists each attempt's status and retry decision (`retry` or `final`). Treat a failed run as final only when `retry_pending` is false.

Operational guidance:

- Define max runtime per workflow class.
- Alert on runs stuck in non-terminal states beyond threshold.
- Track failure signatures for prioritization.
