// Record compiled asset and input hashes; image installation rejects stale UI.
import {createHash} from 'node:crypto';
import {readFile, readdir, writeFile} from 'node:fs/promises';
import {join} from 'node:path';
const digest = async path => createHash('sha256').update(await readFile(path)).digest('hex');
const inputs = ['package.json', 'package-lock.json', 'index.html', 'tsconfig.json', 'vite.config.ts', 'build-manifest.mjs'];
async function sourceFiles(directory) {
  for (const entry of await readdir(directory, {withFileTypes:true})) {
    const path=join(directory,entry.name);
    if (entry.isDirectory()) await sourceFiles(path);
    else if (entry.isFile()) inputs.push(path);
    else throw new Error('Console source must contain regular files');
  }
}
await sourceFiles('src');inputs.sort();
const root = '../portal/console';
const notices = await Promise.all(['react', 'react-dom', 'scheduler'].map(async name => {
  const metadata = JSON.parse(await readFile('node_modules/' + name + '/package.json'));
  return name + ' ' + metadata.version + '\n' + await readFile('node_modules/' + name + '/LICENSE', 'utf8');
}));
await writeFile(join(root, 'THIRD-PARTY-NOTICES.txt'), notices.join('\n\n'));
const assets = ['index.html', 'THIRD-PARTY-NOTICES.txt', ...(await readdir(join(root, 'assets'))).sort().map(name => 'assets/' + name)];
await writeFile(join(root, 'build-manifest.json'), JSON.stringify({schema: 1,
  inputs: Object.fromEntries(await Promise.all(inputs.map(async path => [path, await digest(path)]))),
  assets: Object.fromEntries(await Promise.all(assets.map(async path => [path, await digest(join(root, path))])))}, null, 2) + '\n');
