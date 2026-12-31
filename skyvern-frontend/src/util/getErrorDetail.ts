// API errors carry the actionable text in the FastAPI `detail`, not the generic
// axios "Request failed with status code N" message. Prefer the detail and fall
// back to the message so error UI surfaces the server's guidance.
function getErrorDetail(error: unknown): string | undefined {
  if (error && typeof error === "object") {
    const detail = (error as { response?: { data?: { detail?: unknown } } })
      .response?.data?.detail;
    if (typeof detail === "string") {
      return detail;
    }
    if (
      detail &&
      typeof detail === "object" &&
      "message" in detail &&
      typeof detail.message === "string"
    ) {
      return detail.message;
    }
    const message = (error as { message?: unknown }).message;
    if (typeof message === "string") {
      return message;
    }
  }
  return undefined;
}

// The code that a SkyvernHTTPException sends beside its `detail`. A refused stream has no axios response, so it brings
// the code itself.
function getErrorCode(error: unknown): string | undefined {
  if (!error || typeof error !== "object") {
    return undefined;
  }
  const { errorCode, response } = error as {
    errorCode?: unknown;
    response?: { data?: { error_code?: unknown } };
  };
  const code = errorCode ?? response?.data?.error_code;
  return typeof code === "string" ? code : undefined;
}

// The server refuses executables, scripts, HTML/SVG and mislabeled documents with a 415.
function getUploadTypeRejection(error: unknown): string | undefined {
  const status = (error as { response?: { status?: unknown } } | null)?.response
    ?.status;
  return status === 415 ? getErrorDetail(error) : undefined;
}

export { getErrorCode, getErrorDetail, getUploadTypeRejection };
