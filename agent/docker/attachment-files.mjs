import { constants } from 'node:fs';
import { open, realpath } from 'node:fs/promises';
import { basename, resolve, sep } from 'node:path';

// Check the opened inode, then stream bytes with backpressure. No base64 copy.
export async function loadAttachmentFile(path, roots = ['/workspace', '/attachments']) {
  if (typeof path !== 'string') throw new Error('Attachment path required');
  const allowed = await Promise.all(roots.map(root => realpath(root)));
  const canonical = await realpath(resolve(allowed[0], path));
  const inside = value => allowed.some(root => value.startsWith(root + sep));
  if (!inside(canonical)) throw new Error('Attachment path escapes allowed folders');
  const file = await open(canonical, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const opened = await realpath(`/proc/self/fd/${file.fd}`);
    const stat = await file.stat();
    if (!inside(opened) || !stat.isFile() || stat.size > 100 * 1024 * 1024) throw new Error('Invalid or oversized attachment file (100 MiB maximum)');
    async function* chunks() {
      const buffer = Buffer.alloc(65536);
      let remaining = stat.size;
      while (remaining > 0) {
        const {bytesRead} = await file.read(buffer, 0, Math.min(buffer.length, remaining), null);
        if (!bytesRead) throw new Error('Attachment file changed during upload');
        remaining -= bytesRead;
        yield Buffer.from(buffer.subarray(0, bytesRead));
      }
    }
    return {filename:basename(canonical), size:stat.size, stream:chunks(), close:() => file.close()};
  } catch (error) {
    await file.close();
    throw error;
  }
}
