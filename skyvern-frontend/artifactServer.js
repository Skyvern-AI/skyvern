import express from "express";
import { rateLimit } from "express-rate-limit";
import fs from "fs";
import { isIPv4 } from "net";
import path from "path";
import cors from "cors";
import process from "process";
import { fileURLToPath } from "url";

// Where the backend writes artifacts: a source checkout, the published Docker images, docker-compose-local.yml.
const DEFAULT_ARTIFACTS_ROOTS = [
  path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "../skyvern/artifacts",
  ),
  "/data/artifacts",
  "/app/skyvern/artifacts",
];
// Far above what the web app asks for: it reads recordings in 1 MB pieces, and viewers behind one proxy share the count.
const MAX_REQUESTS_PER_MINUTE = 6000;
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

export function createSafePath(...artifactsRoots) {
  let warnedAboutRoots = false;

  return function safePath(requestedPath) {
    if (typeof requestedPath !== "string" || requestedPath.length === 0) {
      return null;
    }

    const roots = artifactsRoots.flatMap(existingFolder);
    if (roots.length === 0 && !warnedAboutRoots) {
      console.warn(
        `No artifacts folder at ${artifactsRoots.join(", ")}. Set ARTIFACTS_ROOT or ARTIFACT_STORAGE_PATH to the backend's folder.`,
      );
      warnedAboutRoots = true;
    }

    for (const candidate of candidatePaths(requestedPath)) {
      for (const root of roots) {
        const resolved = insideRoot(root, candidate);
        if (resolved) return resolved;
      }
    }
    return null;
  };
}

function existingFolder(folder) {
  try {
    return [fs.realpathSync(folder)];
  } catch {
    return [];
  }
}

// Managed uploads are percent-encoded file:// URIs, while legacy artifact URIs carry the raw path, so try the decoded
// path first and the raw path second; both go through the same root check.
function candidatePaths(requestedPath) {
  if (!requestedPath.startsWith("file://")) return [requestedPath];
  const candidates = [];
  try {
    candidates.push(fileURLToPath(requestedPath));
  } catch {
    // Not a valid file URL (a relative root, a bare %, a host): only the raw path applies.
  }
  candidates.push(requestedPath.slice("file://".length));
  return candidates;
}

function insideRoot(root, filePath) {
  // Validation and reading retain a TOCTOU race, accepted because it requires local write access inside the artifacts root.
  try {
    const resolved = fs.realpathSync(path.resolve(filePath));
    // The root itself is a folder, never a file to serve, so the prefix check alone decides.
    if (!resolved.startsWith(root + path.sep)) {
      return null;
    }
    if (!fs.statSync(resolved).isFile()) {
      return null;
    }
    return resolved;
  } catch {
    return null;
  }
}

// The web app and this server share a host name and differ in the port. A domain name needs ARTIFACT_ALLOWED_ORIGIN.
function isSameHost(origin, host) {
  try {
    const page = new URL(origin).hostname;
    const server = new URL(`http://${host}`).hostname;
    const isDomainName = page.includes(".") && !isIPv4(page);
    return (
      (page === server && !isDomainName) ||
      (LOOPBACK_HOSTS.has(page) && LOOPBACK_HOSTS.has(server))
    );
  } catch {
    return false;
  }
}

export function createApp({
  artifactsRoot = process.env.ARTIFACTS_ROOT,
  allowedOrigin = process.env.ARTIFACT_ALLOWED_ORIGIN,
} = {}) {
  const app = express();
  const backendRoots = [
    process.env.ARTIFACT_STORAGE_PATH,
    ...DEFAULT_ARTIFACTS_ROOTS,
  ].filter(Boolean);
  const safePath = createSafePath(
    ...(artifactsRoot ? [artifactsRoot] : backendRoots),
  );

  app.use(
    cors((req, callback) => {
      const { origin, host } = req.headers;
      callback(null, { origin: allowedOrigin || isSameHost(origin, host) });
    }),
  );
  app.use(
    rateLimit({
      windowMs: 60_000,
      limit: MAX_REQUESTS_PER_MINUTE,
      standardHeaders: "draft-8",
      legacyHeaders: false,
      validate: { xForwardedForHeader: false, forwardedHeader: false },
    }),
  );

  app.get("/artifact/recording", (req, res) => {
    const filePath = safePath(req.query.path);
    if (!filePath) return res.status(403).send("Forbidden");
    let videoSize;
    try {
      videoSize = fs.statSync(filePath).size;
    } catch {
      return res.status(403).send("Forbidden");
    }
    const range = req.headers.range;

    const contentType = filePath.endsWith(".mp4") ? "video/mp4" : "video/webm";
    const handleStreamError = (err) => {
      console.error("Failed to stream recording artifact", err);
      if (res.headersSent) {
        res.destroy();
        return;
      }
      res.status(403).end();
    };

    if (!range) {
      res.writeHead(200, {
        "Content-Length": videoSize,
        "Content-Type": contentType,
        "Accept-Ranges": "bytes",
      });
      fs.createReadStream(filePath).on("error", handleStreamError).pipe(res);
      return;
    }

    const chunkSize = 1 * 1e6;
    const start = Number(range.replace(/\D/g, ""));
    const end = Math.min(start + chunkSize, videoSize - 1);
    const contentLength = end - start + 1;
    res.writeHead(206, {
      "Content-Range": `bytes ${start}-${end}/${videoSize}`,
      "Accept-Ranges": "bytes",
      "Content-Length": contentLength,
      "Content-Type": contentType,
    });
    fs.createReadStream(filePath, { start, end })
      .on("error", handleStreamError)
      .pipe(res);
  });

  app.get("/artifact/image", (req, res) => {
    const filePath = safePath(req.query.path);
    if (!filePath) return res.status(403).send("Forbidden");
    res.sendFile(filePath, (err) => {
      if (!err) return;
      console.error("Failed to send image artifact", err);
      if (res.headersSent) {
        res.destroy();
        return;
      }
      res.status(403).end();
    });
  });

  app.get("/artifact/json", (req, res) => {
    const filePath = safePath(req.query.path);
    if (!filePath) return res.status(403).send("Forbidden");
    let contents;
    try {
      contents = fs.readFileSync(filePath);
    } catch (err) {
      console.error("Failed to read JSON artifact", err);
      return res.status(403).send("Forbidden");
    }
    try {
      res.json(JSON.parse(contents));
    } catch (err) {
      console.error("Failed to parse JSON artifact", err);
      res.status(500).send("Internal Server Error");
    }
  });

  app.get("/artifact/text", (req, res) => {
    const filePath = safePath(req.query.path);
    if (!filePath) return res.status(403).send("Forbidden");
    try {
      const contents = fs.readFileSync(filePath);
      res.send(contents);
    } catch (err) {
      console.error("Failed to read text artifact", err);
      res.status(403).send("Forbidden");
    }
  });

  return app;
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  const app = createApp();
  const artifactPort = parseInt(process.env.ARTIFACT_PORT ?? "", 10) || 9090;
  // The npm scripts pass --local; a container has to answer its published port.
  const localAddress = process.argv.includes("--local")
    ? "127.0.0.1"
    : undefined;
  const bindAddress = process.env.ARTIFACT_BIND_ADDRESS || localAddress;

  app.listen(artifactPort, bindAddress, () => {
    console.log(
      `Artifact server listening on ${bindAddress ?? "every address"}, port ${artifactPort}`,
    );
  });
}
