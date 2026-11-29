// Build the Mac app's Screen Sharing Python. Only publish a cache after a relocated copy
// imports all its wheels, finds JPEG support and passes the macOS 14 load-command checks.
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const THIS = fileURLToPath(import.meta.url);
const ROOT = path.dirname(path.dirname(THIS));
const REQS = path.join(ROOT, 'tools/screen/requirements.txt');
const SCRIPT = path.join(ROOT, 'tools/screen/screen.py');
const SHA = '6f304f4ec30854611f23316578302235fb517cd970519ecdd11a8c4db87fd843';
const URL = 'https://github.com/astral-sh/python-build-standalone/releases/download/20260414/cpython-3.14.4%2B20260414-aarch64-apple-darwin-install_only_stripped.tar.gz';
export const screenTools = path.join(os.homedir(), '.cache/webssh-build/screen-tools');
const python = path.join(screenTools, 'python');
const notice = path.join(screenTools, 'NOTICE.txt');
const stamp = path.join(screenTools, 'complete.json');

function digest(file) {
  return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

function recipe() {
  return [THIS, REQS, SCRIPT].map(digest).join('-');
}

function* files(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const name = path.join(dir, entry.name);
    if (entry.isDirectory()) yield* files(name);
    else yield name;
  }
}

function inventory(root) {
  return Object.fromEntries([...files(root)].sort().map((file) =>
    [path.relative(root, file), fs.lstatSync(file).isSymbolicLink() ? fs.readlinkSync(file) : digest(file)]));
}

export function screenToolsComplete() {
  try {
    const state = JSON.parse(fs.readFileSync(stamp, 'utf8'));
    return state.recipe === recipe() && digest(notice) === state.notice &&
      JSON.stringify(state.files) === JSON.stringify(inventory(python));
  } catch {
    return false;
  }
}

// Mach-O executables, bundles, and libraries, including universal binaries. Symlinks keep
// pointing at the same signed object in the app.
export function* machObjects(root) {
  for (const file of files(root)) {
    if (!fs.lstatSync(file).isFile()) continue;
    const fd = fs.openSync(file, 'r');
    const magic = Buffer.alloc(4);
    try {
      fs.readSync(fd, magic, 0, 4, 0);
    } finally {
      fs.closeSync(fd);
    }
    if (/^(feedface|feedfacf|cefaedfe|cffaedfe|cafebabe|cafebabf|bebafeca|bfbafeca)$/.test(magic.toString('hex'))) yield file;
  }
}

// The libraries inside some wheels (Pillow's) still carry a search path of the machine that built them
// (/Users/runner/work/…). Nothing is found there on anyone's Mac, and nothing should ever be looked for there:
// such paths are taken out. Changing a binary undoes its signature, and an unsigned binary does not load on Apple
// Silicon, so it is signed again (ad hoc here; the app's own signature replaces it when the app is packaged).
function dropForeignSearchPaths(file) {
  const commands = execFileSync('/usr/bin/otool', ['-arch', 'all', '-l', file], { encoding: 'utf8' });
  const foreign = [...new Set([...commands.matchAll(/cmd LC_RPATH\s+cmdsize \d+\s+path (.+?) \(offset/g)].map((match) => match[1]).filter((dir) => !/^(\/usr\/lib\/|\/System\/Library\/|@(rpath|loader_path|executable_path)(\/|$))/.test(dir)))];
  if (foreign.length === 0) return 0;
  for (const dir of foreign) execFileSync('/usr/bin/install_name_tool', ['-delete_rpath', dir, file], { stdio: ['ignore', 'ignore', 'ignore'] });
  execFileSync('/usr/bin/codesign', ['--force', '--sign', '-', file], { stdio: ['ignore', 'ignore', 'ignore'] });
  return foreign.length;
}

function checkMach(file) {
  const run = (opt) => execFileSync('/usr/bin/otool', ['-arch', 'all', opt, file], { encoding: 'utf8' });
  const systemOrRelative = /^(\/usr\/lib\/|\/System\/Library\/|@(rpath|loader_path|executable_path)(\/|$))/;
  // A library's own name (LC_ID_DYLIB) is the first thing `otool -L` lists for it: it is what the library is
  // called, not something it loads. Pillow's bundled libraries carry the path they had where they were built.
  const own = new Set(run('-D').split('\n').slice(1).map((line) => line.trim()).filter(Boolean));
  for (const line of run('-L').split('\n')) {
    const dep = /^\s+(.+?) \(compatibility version /.exec(line)?.[1];
    if (dep && !own.has(dep) && !systemOrRelative.test(dep)) throw new Error(`${file} loads ${dep}`);
  }
  const commands = run('-l');
  for (const match of commands.matchAll(/cmd LC_RPATH\s+cmdsize \d+\s+path (.+?) \(offset/g)) {
    if (!systemOrRelative.test(match[1])) throw new Error(`${file} has external rpath ${match[1]}`);
  }
  const versions = [...commands.matchAll(/cmd LC_BUILD_VERSION\s+cmdsize \d+\s+platform (\S+)\s+minos ([\d.]+)|cmd LC_VERSION_MIN_MACOSX\s+cmdsize \d+\s+version ([\d.]+)/g)];
  if (!versions.length) throw new Error(`${file} has no minimum macOS version`);
  for (const [, platform, min, legacy] of versions) {
    const version = min || legacy;
    const [major, ...rest] = version.split('.').map(Number);
    if ((platform && !/^(1|macos)$/i.test(platform)) || major > 14 || (major === 14 && rest.some(Boolean))) {
      throw new Error(`${file} requires ${platform || 'macOS'} ${version}`);
    }
  }
}

function licences(root) {
  const lib = path.join(root, 'lib/python3.14');
  const site = path.join(lib, 'site-packages');
  const read = (f) => fs.readFileSync(f, 'utf8');
  const result = [`CPython 3.14.4 — Python Software Foundation License\n${URL}\nSHA-256 ${SHA}\n${read(path.join(lib, 'LICENSE.txt'))}`];
  for (const name of fs.readdirSync(site).filter((s) => s.endsWith('.dist-info') && !/^(pip|setuptools)-/.test(s)).sort()) {
    const dist = path.join(site, name);
    const meta = read(path.join(dist, 'METADATA'));
    const field = (label) => meta.match(new RegExp(`^${label}: (.+)$`, 'm'))?.[1];
    const licence = field('License-Expression') || field('License');
    if (!licence) throw new Error(`Missing licence name for ${name}`);
    result.push(`\n${field('Name')} ${field('Version')} — ${licence}`);
    for (const file of files(dist)) {
      if (file.includes('/licenses/') || /license|copying|notice/i.test(path.basename(file))) result.push(read(file));
    }
  }
  return result.join('\n') + '\n';
}

function prune(root) {
  function visit(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const file = path.join(dir, entry.name);
      const rel = path.relative(root, file);
      const discard = /^(include|share|man)$/.test(rel) ||
        /^lib\/python3\.14\/(test|ensurepip|idlelib|tkinter|turtledemo|lib2to3|config-.*-darwin)$/.test(rel) ||
        /^lib\/(tcl|tk|itcl|tdbc|libtcl|libtk|Tcl\.framework|Tk\.framework)/i.test(rel) ||
        /^lib\/python3\.14\/lib-dynload\/_tkinter.*\.so$/.test(rel) ||
        /^lib\/python3\.14\/site-packages\/(pip|setuptools|_distutils_hack|distutils-precedence\.pth|(?:pip|setuptools)-[^/]+\.dist-info)$/.test(rel) ||
        /^lib\/python3\.14\/site-packages\/(numpy|PIL)\/(.*\/)?tests$/i.test(rel) ||
        /^bin\/(pip|idle|2to3|wish|tclsh|python.*-config|f2py|numpy-config)/.test(rel) ||
        entry.name === '__pycache__' || /\.(pyc|a)$/.test(entry.name);
      if (discard) fs.rmSync(file, { recursive: true, force: true });
      else if (entry.isDirectory()) visit(file);
    }
  }
  visit(root);
  // Some distributions link to the development tools and headers that were just removed.
  for (const file of files(root)) {
    if (fs.lstatSync(file).isSymbolicLink() && !fs.existsSync(file)) fs.unlinkSync(file);
  }
}

function build() {
  fs.mkdirSync(screenTools, { recursive: true });
  const work = fs.mkdtempSync(path.join(screenTools, 'build-'));
  const stage = path.join(work, 'python');
  const run = (file, args, env = {}) => execFileSync(file, args, { cwd: work, env, stdio: 'inherit' });
  try {
    const archive = path.join(screenTools, 'cpython-3.14.4.tar.gz');
    if (!fs.existsSync(archive) || digest(archive) !== SHA) {
      const fresh = path.join(work, 'download');
      run('/usr/bin/curl', ['-q', '-fLsS', '--proto', '=https', '-o', fresh, URL]);
      if (digest(fresh) !== SHA) throw new Error('CPython archive SHA-256 mismatch');
      fs.renameSync(fresh, archive);
    }
    run('/usr/bin/tar', ['-xzf', archive, '-C', work]);
    const report = path.join(work, 'pip-report.json');
    run(path.join(stage, 'bin/python3'), ['-m', 'pip', 'install', '--report', report, '--disable-pip-version-check', '--no-cache-dir', '--no-compile', '--only-binary=:all:', '-r', REQS],
      { HOME: work, TMPDIR: work, PATH: '/usr/bin:/bin', PIP_CONFIG_FILE: '/dev/null', PYTHONDONTWRITEBYTECODE: '1' });
    const wheels = JSON.parse(fs.readFileSync(report, 'utf8')).install.map(({ metadata, download_info }) => ({
      name: metadata.name, version: metadata.version, url: download_info.url, sha256: download_info.archive_info.hashes.sha256,
    }));
    const text = licences(stage);
    prune(stage);
    let dropped = 0;
    for (const file of machObjects(stage)) dropped += dropForeignSearchPaths(file);
    if (dropped) console.log(`  ${dropped} search path(s) of the wheels' build machines taken out`);
    const relocated = path.join(fs.mkdtempSync(path.join(work, 'relocation-')), 'new python');
    fs.cpSync(stage, relocated, { recursive: true, verbatimSymlinks: true });
    // Hide the original so an absolute reference to the build prefix fails even on the build Mac.
    fs.renameSync(stage, path.join(work, 'original'));
    const exe = path.join(relocated, 'bin/python3');
    run(exe, ['-B', '-c', "import asyncvnc, PIL.Image, numpy, cryptography.hazmat.primitives.ciphers; from PIL import features; assert features.check('jpg')"]);
    run(exe, ['-B', SCRIPT, '--help']);
    for (const file of machObjects(relocated)) checkMach(file);
    for (const file of files(relocated)) {
      if (fs.lstatSync(file).isSymbolicLink() && !fs.realpathSync(file).startsWith(relocated + path.sep)) throw new Error(`External symlink: ${file}`);
    }
    // Publish the completion stamp last. An interrupted copy is rebuilt at the next run.
    fs.rmSync(stamp, { force: true });
    if (fs.existsSync(python)) fs.renameSync(python, path.join(work, 'previous'));
    fs.renameSync(relocated, python);
    fs.writeFileSync(notice, text);
    fs.writeFileSync(stamp, JSON.stringify({ interpreter: { url: URL, sha256: SHA }, wheels, recipe: recipe(), files: inventory(python), notice: digest(notice) }));
  } finally {
    fs.rmSync(work, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === THIS) {
  try {
    if (!screenToolsComplete()) build();
    const kb = Number(execFileSync('/usr/bin/du', ['-sk', python], { encoding: 'utf8' }).split('\t')[0]);
    console.log(`CPython 3.14.4 screen tools: ${(kb * 1024 / 1e6).toFixed(1)} MB\n${URL}`);
  } catch (err) {
    console.error(err.message);
    process.exitCode = 1;
  }
}
