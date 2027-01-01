// Cross-site frames can throw even when reading the storage object itself.
export function readStorage<T>(read: () => T): T | null {
  try {
    return read();
  } catch {
    return null;
  }
}
