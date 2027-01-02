import { useEffect, useState } from "react";

export type PageColumns = [left: number, right: number];
const wholePage: PageColumns = [0, 1];

export function pageColumns({ data, width, height }: ImageData): PageColumns {
  let left = width;
  let right = 0;
  function differs(pixel: number, edge: number) {
    for (let channel = 0; channel < 4; channel++) {
      if (Math.abs(data[pixel + channel]! - data[edge + channel]!) > 8)
        return true;
    }
    return false;
  }

  // Compare with each row's own edges so full-width bars count only where they have content.
  for (let y = 0; y < height; y++) {
    const start = y * width * 4;
    const end = start + (width - 1) * 4;
    for (let x = 1; x < left; x++) {
      if (differs(start + x * 4, start)) left = x;
    }
    for (let x = width - 2; x >= right; x--) {
      if (differs(start + x * 4, end)) right = x + 1;
    }
  }
  return left < right ? [left / width, right / width] : wholePage;
}

function readColumns(image: HTMLImageElement): PageColumns {
  const canvas = document.createElement("canvas");
  const width = image.naturalWidth;
  const height = Math.min(image.naturalHeight, width * 0.45);
  canvas.width = 240;
  canvas.height = Math.max(1, Math.round((height * canvas.width) / width));
  const context = canvas.getContext("2d");
  if (!context) return wholePage;
  context.drawImage(
    image,
    0,
    0,
    width,
    height,
    0,
    0,
    canvas.width,
    canvas.height,
  );
  return pageColumns(context.getImageData(0, 0, canvas.width, canvas.height));
}

export function usePageColumns(src?: string) {
  const [result, setResult] = useState<{ src: string; columns: PageColumns }>();
  useEffect(() => {
    if (!src) return;
    // The displayed image has no crossOrigin so it can still load when canvas access is denied.
    const image = new Image();
    image.crossOrigin = "anonymous";
    image.onerror = () => setResult({ src, columns: wholePage });
    image.onload = () => {
      try {
        setResult({ src, columns: readColumns(image) });
      } catch {
        setResult({ src, columns: wholePage });
      }
    };
    image.src = src;
    return () => {
      image.onload = image.onerror = null;
    };
  }, [src]);
  return result?.src === src ? result?.columns : undefined;
}
