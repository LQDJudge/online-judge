import { readFile, realpath, stat } from 'node:fs/promises';
import { resolve, sep } from 'node:path';

// Read inside the sandbox and upload contents, never host filenames. Large
// generated test inputs therefore stay out of model tool-call arguments.
export async function loadProblemFiles(manifestPath, workspace = '/workspace') {
  const root = await realpath(workspace);
  async function read(path, maximum) {
    if (typeof path !== 'string') throw new Error('Package file path required');
    const canonical = await realpath(resolve(root, path));
    if (!canonical.startsWith(root + sep)) throw new Error('Package path escapes workspace');
    const metadata = await stat(canonical);
    if (!metadata.isFile() || metadata.size > maximum) throw new Error('Invalid or oversized package file');
    const content = new TextDecoder('utf-8', {fatal:true, ignoreBOM:true}).decode(await readFile(canonical));
    if (Buffer.byteLength(content) > maximum) throw new Error('Package file grew beyond limit');
    return content;
  }
  const manifest = JSON.parse(await read(manifestPath, 100000));
  if (!Array.isArray(manifest.cases) || manifest.cases.length > 200 || !Array.isArray(manifest.solutions) || manifest.solutions.length > 12) throw new Error('Invalid manifest case/solution count');
  const payload = {
    code: manifest.code, name: manifest.name,
    ...(Object.hasOwn(manifest, 'organization_id') ? {organization_id:manifest.organization_id} : {}),
    time_limit: manifest.time_limit ?? 2, memory_limit: manifest.memory_limit ?? 262144,
    statement: await read(manifest.statement_path, 100000),
    editorial: await read(manifest.editorial_path, 100000),
    generator: await read(manifest.generator_path, 65536),
    generator_language: manifest.generator_language ?? 'python',
    test_data_mode: manifest.test_data_mode ?? 'static',
    validator: await read(manifest.validator_path, 65536),
    validator_language: manifest.validator_language ?? 'python',
    checker: manifest.checker ?? 'standard', checker_args: manifest.checker_args ?? {},
    checker_source: manifest.checker_source_path ? await read(manifest.checker_source_path, 65536) : '',
    solutions: [], cases: [],
  };
  for (const solution of manifest.solutions) payload.solutions.push({name:solution.name, language:solution.language, expected:solution.expected ?? 'AC', source:await read(solution.source_path, 65536)});
  let bytes = 0;
  for (const test of manifest.cases) {
    const input = await read(test.input_path, 2 * 1024 * 1024);
    const output = await read(test.output_path, 2 * 1024 * 1024);
    bytes += Buffer.byteLength(input) + Buffer.byteLength(output);
    if (bytes > 20 * 1024 * 1024) throw new Error('Test data exceeds 20 MiB');
    payload.cases.push({input, output, points:test.points ?? 1, ...(test.generator_args === undefined ? {} : {generator_args:test.generator_args})});
  }
  if (Buffer.byteLength(JSON.stringify(payload)) > 24 * 1024 * 1024) throw new Error('Serialized package exceeds gateway body limit');
  return payload;
}
