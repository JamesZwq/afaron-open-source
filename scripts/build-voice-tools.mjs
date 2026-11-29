// Build the speech tools that the Mac app carries inside itself, so that voice input works on a
// Mac without Homebrew:
//
//   ~/.cache/webssh-build/voice-tools/bin/
//     ffmpeg          FFmpeg cut down to what turns a browser's recording into raw 16-bit PCM:
//                     WebM/Matroska, MP4 (also fragmented), Ogg and WAV in; FFmpeg's own Opus,
//                     AAC and PCM decoders; resampling; s16le out, from and to a file or a pipe.
//                     Static, LGPL only, no outside libraries.
//     whisper-cli     whisper.cpp, static, with Metal (the shaders are inside the program)
//     whisper-server
//     NOTICE.txt      names, versions, the exact build lines, the licences, where the source is
//
//   node scripts/build-voice-tools.mjs           build what is missing; a finished build of the
//                                                pinned versions is kept
//   node scripts/build-voice-tools.mjs --force   build both again
//   node scripts/build-voice-tools.mjs --keep    keep the unpacked sources and build folders
//
// The sources are pinned releases, checked against their SHA-256 before they are unpacked. A new
// build goes into bin/ only after every check has passed: arm64 only; macOS 14 or later, with no
// newer system function used unchecked (clang's availability warnings); nothing loaded from
// outside /usr/lib and /System/Library; for whisper.cpp, no instructions an M1 lacks; no GPL code
// in ffmpeg, and the notice of every other licence in NOTICE.txt; ffmpeg decodes a test tone the
// two ways webssh runs it.
//
// Needs Xcode's command-line tools and cmake. Nothing is installed: a missing tool is named, with
// the command that installs it. Downloads, builds and logs stay in ~/.cache/webssh-build/voice-tools.

import { execFileSync, spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const TOOLS = path.join(os.homedir(), '.cache', 'webssh-build', 'voice-tools');
const DOWNLOADS = path.join(TOOLS, 'downloads');
const WORK = path.join(TOOLS, 'work');
const STAGE = path.join(WORK, 'staged');
const LOGS = path.join(TOOLS, 'logs');
const STATE = path.join(TOOLS, 'state');
const BIN = path.join(TOOLS, 'bin');
const MACOS_MIN = '14.0';
const JOBS = String(os.availableParallelism());
const FORCE = process.argv.includes('--force');
const KEEP = process.argv.includes('--keep');
// Raised when the steps change in a way the pinned versions and build lines below do not show.
const RECIPE = 1;

// What a build runs with: only the system's and Xcode's tools (no Homebrew compiler, pkg-config,
// ccache or library can find its way in), and macOS 14 as the oldest system to run on.
const BUILD_ENV = {
  PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
  HOME: os.homedir(),
  TMPDIR: os.tmpdir(),
  LANG: 'C',
  LC_ALL: 'C',
  MACOSX_DEPLOYMENT_TARGET: MACOS_MIN,
  ...(process.env.DEVELOPER_DIR ? { DEVELOPER_DIR: process.env.DEVELOPER_DIR } : {}),
};

// A new release: its version and the SHA-256 of its source archive.
const FFMPEG_VERSION = '8.1.3';
const WHISPER_VERSION = '1.9.6';

const FFMPEG = {
  name: 'FFmpeg',
  version: FFMPEG_VERSION,
  url: `https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz`,
  file: `ffmpeg-${FFMPEG_VERSION}.tar.xz`,
  sha256: '7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3',
  dir: `ffmpeg-${FFMPEG_VERSION}`,
  outputs: ['ffmpeg'],
  // Only what webssh's two commands need (server/voice.ts and server/voicestream.ts):
  //   ffmpeg -nostdin -hide_banner -loglevel error -i <file> -vn -ac 1 -ar 16000 -t <n> -f s16le pipe:1
  //   ffmpeg -hide_banner -loglevel error -probesize 4096 -analyzeduration 0 -fflags +nobuffer
  //          -i pipe:0 -vn -ac 1 -ar <16000|24000> -t <n> -flush_packets 1 -f s16le pipe:1
  // Containers: WebM/Matroska (Chrome, Firefox, Android), MP4 and fragmented MP4 (Safari, and
  // Opus in MP4), Ogg, WAV. Decoders: FFmpeg's own Opus and AAC (HE-AAC included), and the PCM
  // kinds a WAV file holds. aresample is the filter libavfilter puts in to change the rate and the
  // channels; aformat, anull and atrim, which the ffmpeg program needs for any audio, come with it
  // (configure's ffmpeg_select). --disable-autodetect keeps out everything not named here,
  // AudioToolbox, VideoToolbox, zlib and iconv included. configure still hands CoreFoundation,
  // CoreMedia and CoreVideo to libavutil for VideoToolbox, which is not built: -dead_strip_dylibs
  // leaves out what nothing uses, so ffmpeg loads libSystem alone. No --enable-gpl,
  // --enable-version3 or --enable-nonfree: the result is LGPL 2.1 or later. One file is GPL
  // although LICENSE.md does not list it and libavutil builds it on every arm64 Mac:
  // libavutil/aarch64/crc.S (CRC-32 with the CPU's CRC instructions). --disable-arm-crc leaves
  // its code out; av_crc then uses FFmpeg's C version. The build is checked for any other.
  configure: [
    '--cc=clang',
    '--arch=aarch64',
    '--target-os=darwin',
    `--extra-cflags=-mmacosx-version-min=${MACOS_MIN}`,
    `--extra-ldflags=-mmacosx-version-min=${MACOS_MIN} -Wl,-dead_strip_dylibs`,
    '--enable-static',
    '--disable-shared',
    '--disable-autodetect',
    '--disable-everything',
    '--disable-network',
    '--disable-doc',
    '--disable-ffplay',
    '--disable-ffprobe',
    '--disable-avdevice',
    '--disable-swscale',
    '--disable-arm-crc',
    '--enable-protocol=file,pipe',
    '--enable-demuxer=matroska,mov,ogg,wav',
    '--enable-decoder=opus,aac,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8',
    '--enable-parser=opus,aac',
    '--enable-filter=aresample',
    '--enable-encoder=pcm_s16le',
    '--enable-muxer=pcm_s16le',
  ],
};

const WHISPER_DIR = `whisper.cpp-${WHISPER_VERSION}`;
// Flags for all of whisper.cpp's C, C++ and Objective-C code; see the cmake line below.
const WHISPER_FLAGS = `-mcpu=apple-m1 -ffile-prefix-map=$PWD/${WHISPER_DIR}=${WHISPER_DIR} -ffile-prefix-map=$PWD/build=build`;

const WHISPER = {
  name: 'whisper.cpp',
  version: WHISPER_VERSION,
  url: `https://github.com/ggml-org/whisper.cpp/archive/refs/tags/v${WHISPER_VERSION}.tar.gz`,
  file: `${WHISPER_DIR}.tar.gz`,
  sha256: '7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445',
  dir: WHISPER_DIR,
  outputs: ['whisper-cli', 'whisper-server'],
  cmake: [
    '-G',
    'Unix Makefiles',
    '-DCMAKE_BUILD_TYPE=Release',
    '-DCMAKE_C_COMPILER=clang',
    '-DCMAKE_CXX_COMPILER=clang++',
    '-DCMAKE_OSX_ARCHITECTURES=arm64',
    `-DCMAKE_OSX_DEPLOYMENT_TARGET=${MACOS_MIN}`,
    // For every Apple Silicon Mac. GGML_NATIVE would tune the code for the Mac that builds it,
    // and a recent one (M4, M5) has instructions an M1 or M2 does not (SME, I8MM, BF16): the
    // program would crash there. apple-m1 is the oldest; it is also clang's default for arm64.
    // -ffile-prefix-map: ggml's assertion messages name their file (__FILE__), which would carry
    // the folder it was built in, the builder's home folder included; $PWD is filled in when run.
    '-DGGML_NATIVE=OFF',
    `-DCMAKE_C_FLAGS=${WHISPER_FLAGS}`,
    `-DCMAKE_CXX_FLAGS=${WHISPER_FLAGS}`,
    '-DBUILD_SHARED_LIBS=OFF',
    '-DGGML_METAL=ON',
    '-DGGML_METAL_EMBED_LIBRARY=ON',
    '-DGGML_BLAS=ON',
    '-DGGML_BLAS_VENDOR=Apple',
    // OpenMP would be Homebrew's libomp, loaded from /opt/homebrew.
    '-DGGML_OPENMP=OFF',
    '-DGGML_CCACHE=OFF',
    // Built from a release tag: the version is "1.9.6", not "1.9.6-dev" (whisper.cpp's own advice).
    '-DWHISPER_BUILD_IS_DEV=OFF',
    '-DWHISPER_BUILD_EXAMPLES=ON',
    '-DWHISPER_BUILD_SERVER=ON',
    '-DWHISPER_BUILD_TESTS=OFF',
    '-DWHISPER_SDL2=OFF',
    '-DWHISPER_CURL=OFF',
    '-DWHISPER_COREML=OFF',
    // Nothing is looked for in Homebrew's folders (cmake searches its own prefix by default).
    '-DCMAKE_IGNORE_PREFIX_PATH=/opt/homebrew;/usr/local',
  ],
  targets: ['whisper-cli', 'whisper-server'],
};

const step = (text) => console.log(`\n== ${text}`);
const run = (file, args, options = {}) => execFileSync(file, args, { encoding: 'utf8', maxBuffer: 1024 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'], ...options });
const sha256File = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const megabytes = (file) => `${(fs.statSync(file).size / 1024 / 1024).toFixed(1)} MB`;
// As a shell would need it; "$PWD" is left for the shell to fill in.
const quote = (arg) => (/^[\w@%+=:,./-]+$/.test(arg) ? arg : arg.includes('$PWD') ? `"${arg}"` : `'${arg.replaceAll("'", "'\\''")}'`);
const stateFile = (pkg) => path.join(STATE, `${pkg.dir}.json`);
const recipeOf = (pkg) =>
  crypto
    .createHash('sha256')
    .update(JSON.stringify({ RECIPE, MACOS_MIN, version: pkg.version, url: pkg.url, sha256: pkg.sha256, configure: pkg.configure, cmake: pkg.cmake, targets: pkg.targets }))
    .digest('hex');

class Stop extends Error {}

// --- tools ------------------------------------------------------------------------------------

/** The tools a build needs, or a list of what is missing and how to get it. Returns cmake's path. */
function preflight() {
  if (process.platform !== 'darwin' || os.arch() !== 'arm64') {
    throw new Stop('These are the Apple Silicon (arm64) tools: run this on an Apple Silicon Mac, with an arm64 Node.js (not under Rosetta).');
  }
  const missing = [];
  // `xcode-select -p` first: running /usr/bin/make or clang without the tools makes macOS open
  // its installer window instead of failing.
  let developer = '';
  try {
    developer = run('/usr/bin/xcode-select', ['-p']).trim();
  } catch {
    // none
  }
  if (!developer || !fs.existsSync(developer)) {
    missing.push(['Xcode command-line tools (clang, make, the macOS SDK)', 'xcode-select --install']);
  } else {
    for (const tool of ['clang', 'make', 'strip', 'otool', 'lipo', 'nm', 'codesign']) {
      try {
        run('/usr/bin/xcrun', ['--find', tool]);
      } catch {
        missing.push([`${tool} (part of Xcode's command-line tools)`, 'xcode-select --install']);
      }
    }
  }
  const cmake = [...(process.env.PATH ?? '').split(':').filter(Boolean).map((dir) => path.join(dir, 'cmake')), '/opt/homebrew/bin/cmake', '/usr/local/bin/cmake', '/Applications/CMake.app/Contents/bin/cmake'].find((file) => {
    try {
      fs.accessSync(file, fs.constants.X_OK);
      return true;
    } catch {
      return false;
    }
  });
  if (!cmake) {
    missing.push(['cmake', 'brew install cmake   (or the CMake app from https://cmake.org/download/, in /Applications)']);
  } else {
    // 3.20: dependency files, from which the licences of everything compiled in are checked.
    const version = run(cmake, ['--version']).match(/cmake version (\d+)\.(\d+)/);
    if (!version || Number(version[1]) * 100 + Number(version[2]) < 320) missing.push([`cmake 3.20 or later (${cmake} is ${version ? `${version[1]}.${version[2]}` : 'unknown'})`, 'brew upgrade cmake']);
  }
  if (missing.length > 0) {
    throw new Stop(`Missing what the build needs:\n${missing.map(([what, how]) => `  - ${what}\n      install: ${how}`).join('\n')}\nNothing was downloaded, built or installed.`);
  }
  return cmake;
}

/** Run a build step with its output in the log; on failure, show the end of the log. */
function logged(label, file, args, { cwd, log }) {
  const fd = fs.openSync(log, 'a');
  fs.writeSync(fd, `\n$ ${[file, ...args].map(quote).join(' ')}\n`);
  const started = Date.now();
  const result = spawnSync(file, args, { cwd, env: BUILD_ENV, stdio: ['ignore', fd, fd] });
  fs.closeSync(fd);
  if (result.status !== 0) {
    const tail = fs.readFileSync(log, 'utf8').trimEnd().split('\n').slice(-40).join('\n');
    throw new Stop(`${label} failed (${result.error ? result.error.message : result.signal ? `signal ${result.signal}` : `exit ${result.status}`}). The end of ${log}:\n\n${tail}`);
  }
  console.log(`  ${label}: ${((Date.now() - started) / 1000).toFixed(0)} s`);
}

// --- sources ----------------------------------------------------------------------------------

/** The pinned source release, downloaded once and checked against its SHA-256 every time. */
function source(pkg) {
  fs.mkdirSync(DOWNLOADS, { recursive: true });
  const file = path.join(DOWNLOADS, pkg.file);
  if (fs.existsSync(file)) {
    if (sha256File(file) === pkg.sha256) return file;
    console.log(`  ${pkg.file} does not match its pinned SHA-256: downloading it again`);
    fs.rmSync(file);
  }
  const part = `${file}.part`;
  fs.rmSync(part, { force: true });
  console.log(`  downloading ${pkg.url}`);
  execFileSync('/usr/bin/curl', ['-fL', '--proto', '=https', '--proto-redir', '=https', '--retry', '3', '--silent', '--show-error', '-o', part, pkg.url], { stdio: ['ignore', 'inherit', 'inherit'] });
  const got = sha256File(part);
  if (got !== pkg.sha256) {
    fs.rmSync(part, { force: true });
    throw new Stop(`${pkg.url} is not the pinned release (SHA-256 ${got}, expected ${pkg.sha256}). Nothing was built from it.`);
  }
  fs.renameSync(part, file);
  return file;
}

/** A file inside a verified source archive. */
const fromArchive = (pkg, member) => run('/usr/bin/tar', ['-xOf', source(pkg), `${pkg.dir}/${member}`]);

/** Unpacked into a folder of its own, emptied first. */
function unpack(pkg) {
  const archive = source(pkg);
  const into = path.join(WORK, `${pkg.dir}-source`);
  fs.rmSync(into, { recursive: true, force: true });
  fs.mkdirSync(into, { recursive: true });
  run('/usr/bin/tar', ['-xf', archive, '-C', into]);
  const dir = path.join(into, pkg.dir);
  if (!fs.statSync(dir, { throwIfNoEntry: false })?.isDirectory()) throw new Stop(`${pkg.file} does not hold ${pkg.dir}/`);
  return dir;
}

// --- building ---------------------------------------------------------------------------------

/** A built program, made ready to ship (signed ad hoc, so that it runs as it is) and set aside for the checks. */
function stage(from, name, { strip }) {
  fs.mkdirSync(STAGE, { recursive: true });
  const file = path.join(STAGE, name);
  fs.copyFileSync(from, file);
  fs.chmodSync(file, 0o755);
  // Local symbols only, as FFmpeg's own build does on macOS: smaller, and crash reports still
  // name the functions.
  if (strip) run('/usr/bin/strip', ['-x', file]);
  run('/usr/bin/codesign', ['--force', '--sign', '-', file]);
}

function buildFfmpeg(pkg) {
  const src = unpack(pkg);
  const out = path.join(WORK, `${pkg.dir}-build`);
  fs.rmSync(out, { recursive: true, force: true });
  fs.mkdirSync(out, { recursive: true });
  const log = path.join(LOGS, `${pkg.dir}.log`);
  fs.writeFileSync(log, '');
  logged('configure', path.join(src, 'configure'), pkg.configure, { cwd: out, log });
  logged('make', '/usr/bin/make', [`-j${JOBS}`], { cwd: out, log });
  // FFmpeg's build already strips it (strip -x).
  stage(path.join(out, 'ffmpeg'), 'ffmpeg', { strip: false });
  return { src, out, log };
}

function buildWhisper(pkg, cmake) {
  const src = unpack(pkg);
  const out = path.join(WORK, `${pkg.dir}-build`);
  fs.rmSync(out, { recursive: true, force: true });
  fs.mkdirSync(out, { recursive: true });
  const log = path.join(LOGS, `${pkg.dir}.log`);
  fs.writeFileSync(log, '');
  // The build lines are written as run next to the unpacked source (NOTICE.txt shows them so).
  const options = pkg.cmake.map((arg) => arg.replaceAll(`$PWD/${pkg.dir}`, src).replaceAll('$PWD/build', out));
  logged('cmake', cmake, ['-S', src, '-B', out, ...options], { cwd: out, log });
  logged('build', cmake, ['--build', out, '--target', ...pkg.targets, '--parallel', JOBS], { cwd: out, log });
  for (const name of pkg.outputs) stage(path.join(out, 'bin', name), name, { strip: true });
  return { src, out, log };
}

// --- checks -----------------------------------------------------------------------------------

// Instructions of the Arm extensions newer Apple chips have and an M1 does not: I8MM, BF16, SME
// (and SVE registers, which no Apple chip has outside SME's streaming mode).
const NOT_ON_M1 = /^(smmla|ummla|usmmla|usdot|sudot|bfdot|bfmmla|bfmlalb|bfmlalt|bfcvt|bfcvtn|bfcvtn2|smstart|smstop|[fsu]mop[as]|bfmop[as]|sumop[as]|usmop[as])$/;
const SVE_OPERAND = /\b(z\d{1,2}\.[bhsdq]|za\d*[hv]?(\.[bhsdq])?|zt0)\b/;

/** What is wrong with a built program (nothing, when it may ship). */
function problemsOf(file, { m1Only }) {
  const problems = [];
  const archs = run('/usr/bin/lipo', ['-archs', file]).trim();
  if (archs !== 'arm64') problems.push(`architectures ${archs}, not arm64 alone`);
  const libraries = run('/usr/bin/otool', ['-L', file])
    .split('\n')
    .slice(1)
    .map((line) => line.trim().replace(/ \(compatibility version.*$/, ''))
    .filter(Boolean);
  const outside = libraries.filter((lib) => !lib.startsWith('/usr/lib/') && !lib.startsWith('/System/Library/'));
  if (outside.length > 0) problems.push(`loads ${outside.join(', ')}`);
  const commands = run('/usr/bin/otool', ['-l', file]);
  if (/\bcmd LC_RPATH\b/.test(commands)) problems.push('has an LC_RPATH');
  const build = commands.match(/cmd LC_BUILD_VERSION\s+cmdsize \d+\s+platform (\d+)\s+minos (\S+)/);
  if (!build || build[1] !== '1' || build[2] !== MACOS_MIN) problems.push(`built for ${build ? `platform ${build[1]}, macOS ${build[2]}` : 'an unknown system'} (expected macOS ${MACOS_MIN})`);
  // Every copy goes to other people's Macs: no path of the Mac that built it.
  const paths = run('/usr/bin/strings', ['-a', file])
    .split('\n')
    .filter((line) => line.includes(os.homedir()));
  if (paths.length > 0) problems.push(`holds ${paths.length} paths of this Mac, such as ${paths[0].trim().slice(0, 120)}`);
  // System functions newer than macOS 14 are linked weakly, and are fine where the code asks
  // first (@available); clang warns where it does not, which the build log check catches.
  const weak = run('/usr/bin/nm', ['-m', file])
    .split('\n')
    .filter((line) => line.includes('(undefined) weak'))
    .map((line) => line.trim().split(/\s+/).find((word) => word.startsWith('_')) ?? line.trim());
  if (m1Only) {
    const found = new Map();
    for (const line of run('/usr/bin/otool', ['-tv', file]).split('\n')) {
      const [, mnemonic = '', operands = ''] = line.split('\t');
      const op = mnemonic.split('.')[0];
      if (NOT_ON_M1.test(op) || SVE_OPERAND.test(operands)) found.set(op, (found.get(op) ?? 0) + 1);
    }
    if (found.size > 0) problems.push(`has instructions an M1 lacks: ${[...found].map(([op, count]) => `${op} ×${count}`).join(', ')}`);
  }
  return { libraries, weak, problems };
}

/** What the compiler and linker said that would make a program fail on an older macOS. */
function logProblems(log) {
  return fs
    .readFileSync(log, 'utf8')
    .split('\n')
    .filter((line) => /only available on macOS|-Wunguarded-availability|-Wpartial-availability|built for newer macOS/.test(line))
    .map((line) => line.trim().slice(0, 300));
}

/** A source file's licence header: the comments before its first line of code, without the comment marks. */
function licenceHeader(file) {
  const lines = fs.readFileSync(file, 'utf8').split('\n');
  const kept = [];
  let i = 0;
  while (i < lines.length) {
    if (/^\s*$/.test(lines[i])) {
      kept.push('');
      i += 1;
    } else if (/^\s*\/\*/.test(lines[i])) {
      // A documentation comment (/**) after the licence is about the code, not the licence.
      if (/^\s*\/\*\*/.test(lines[i]) && kept.some((line) => line.trim())) break;
      for (; i < lines.length; i += 1) {
        const line = lines[i];
        kept.push(line.replace(/^\s*\/\*+/, '').replace(/\*\/.*$/, '').replace(/^\s*\* ?/, ''));
        if (line.includes('*/')) break;
      }
      i += 1;
    } else if (/^\s*\/\//.test(lines[i])) {
      kept.push(lines[i].replace(/^\s*\/\/ ?/, ''));
      i += 1;
    } else {
      break;
    }
  }
  return kept
    .map((line) => line.trimEnd())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

/**
 * The licence of every FFmpeg source file whose code is in ffmpeg. An object from one of
 * FFmpeg's libraries is linked only when the program uses one of its symbols, and ffmpeg_g (the
 * program before it is stripped) lists them all. LGPL files need nothing more; a GPL file may not
 * be in this build; MIT, BSD, ISC and zlib-style files keep their notices, for NOTICE.txt.
 */
function ffmpegLicences(src, out) {
  const objects = run('/usr/bin/find', [out, '-name', '*.o', '-not', '-path', path.join(out, 'ffbuild', '*')])
    .split('\n')
    .filter(Boolean)
    .sort();
  const inProgram = new Set(
    run('/usr/bin/nm', [path.join(out, 'ffmpeg_g')])
      .split('\n')
      .map((line) => line.trim().split(/\s+/).pop()),
  );
  const defines = new Map();
  let current = '';
  for (const line of run('/usr/bin/nm', ['-gU', ...objects]).split('\n')) {
    if (line.endsWith('.o:')) current = line.slice(0, -1);
    else if (line.trim()) defines.set(current, [...(defines.get(current) ?? []), line.trim().split(/\s+/).pop()]);
  }
  const gpl = [];
  const notices = [];
  const unclear = [];
  for (const object of objects) {
    const rel = path.relative(out, object).replace(/\.o$/, '');
    // The program's own files are linked whole; a library's only when something uses it.
    if (!rel.startsWith('fftools/') && !(defines.get(object) ?? []).some((name) => inProgram.has(name))) continue;
    const source = ['.c', '.S', '.m'].map((ext) => path.join(src, rel + ext)).find((file) => fs.existsSync(file));
    if (!source) continue; // made during the build from FFmpeg's own files (fftools/resources)
    const name = path.relative(src, source);
    const header = licenceHeader(source);
    const flat = header.replace(/\s+/g, ' ');
    if (flat.includes('Lesser General Public License')) continue;
    if (flat.includes('General Public License')) gpl.push(name);
    else if (/Permission|Redistribution|public domain/i.test(flat)) notices.push({ file: name, text: header });
    // No licence at the top: a file of FFmpeg's own (LGPL as a whole), unless one is further down.
    else if (/General Public License|Permission is|Redistribution and use|public domain/i.test(fs.readFileSync(source, 'utf8'))) unclear.push(name);
  }
  return { gpl, notices, unclear };
}

// Code from elsewhere inside whisper-cli and whisper-server; NOTICE.txt carries their notices.
const WHISPER_THIRD_PARTY = ['examples/json.hpp', 'examples/miniaudio.h', 'examples/server/httplib.h', 'examples/stb_vorbis.c'];

/**
 * Every whisper.cpp file the compiler read for the two programs (its dependency files list them):
 * one with a licence of its own must be one NOTICE.txt already names.
 */
function whisperLicences(src, out) {
  const read = new Set();
  for (const dep of run('/usr/bin/find', [out, '-name', '*.o.d']).split('\n').filter(Boolean)) {
    for (const word of fs.readFileSync(dep, 'utf8').split(/[\s\\]+/)) if (word.startsWith(src + path.sep)) read.add(word);
  }
  if (read.size === 0) return ['no dependency files to check the licences with (cmake 3.20 or later writes them)'];
  const problems = [];
  for (const file of [...read].sort()) {
    const rel = path.relative(src, file);
    const header = licenceHeader(file).replace(/\s+/g, ' ');
    if (!WHISPER_THIRD_PARTY.includes(rel) && /Copyright|License|SPDX|public domain/i.test(header)) problems.push(`${rel} has a licence of its own ("${header.slice(0, 100)}"): add its notice to NOTICE.txt and to WHISPER_THIRD_PARTY`);
  }
  return problems;
}

/** A WAV file of 16-bit PCM. */
function wav(samples, rate, channels) {
  const header = Buffer.alloc(44);
  header.write('RIFF', 0);
  header.writeUInt32LE(36 + samples.length, 4);
  header.write('WAVEfmt ', 8);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(channels, 22);
  header.writeUInt32LE(rate, 24);
  header.writeUInt32LE(rate * channels * 2, 28);
  header.writeUInt16LE(channels * 2, 32);
  header.writeUInt16LE(16, 34);
  header.write('data', 36);
  header.writeUInt32LE(samples.length, 40);
  return Buffer.concat([header, samples]);
}

/** ffmpeg decodes one second of a stereo 48 kHz tone the two ways webssh runs it, and is LGPL. */
function smokeTestFfmpeg(ffmpeg) {
  const problems = [];
  const version = run(ffmpeg, ['-hide_banner', '-version']);
  for (const flag of ['--enable-gpl', '--enable-version3', '--enable-nonfree']) if (version.includes(flag)) problems.push(`built with ${flag}`);
  const licence = run(ffmpeg, ['-hide_banner', '-L']).replace(/\s+/g, ' ');
  if (!licence.includes('GNU Lesser General Public License') || !licence.includes('version 2.1 of the License, or (at your option) any later version')) problems.push(`does not say LGPL 2.1 or later: ${licence.slice(0, 300)}`);

  const rate = 48_000;
  const tone = Buffer.alloc(rate * 2 * 2);
  for (let i = 0; i < rate; i += 1) {
    const value = Math.round(Math.sin((2 * Math.PI * 440 * i) / rate) * 8000);
    tone.writeInt16LE(value, i * 4);
    tone.writeInt16LE(value, i * 4 + 2);
  }
  const file = wav(tone, rate, 2);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'webssh-voice-tools-'));
  try {
    const input = path.join(dir, 'tone.wav');
    fs.writeFileSync(input, file);
    // From a pipe, -fflags +nobuffer drops the packet read while the input is looked at: the
    // first 4096 frames of a WAV file (85 ms here). The full FFmpeg does the same.
    const ways = [
      { name: 'from a file at 16 kHz', rate: 16_000, dropped: 0, args: ['-nostdin', '-hide_banner', '-loglevel', 'error', '-i', input, '-vn', '-ac', '1', '-ar', '16000', '-t', '600', '-f', 's16le', 'pipe:1'], input: undefined },
      { name: 'from a pipe at 24 kHz', rate: 24_000, dropped: 4096 / rate, args: ['-hide_banner', '-loglevel', 'error', '-probesize', '4096', '-analyzeduration', '0', '-fflags', '+nobuffer', '-i', 'pipe:0', '-vn', '-ac', '1', '-ar', '24000', '-t', '600', '-flush_packets', '1', '-f', 's16le', 'pipe:1'], input: file },
    ];
    for (const way of ways) {
      const result = spawnSync(ffmpeg, way.args, { input: way.input, maxBuffer: 64 * 1024 * 1024, stdio: [way.input ? 'pipe' : 'ignore', 'pipe', 'pipe'] });
      const pcm = result.stdout ?? Buffer.alloc(0);
      const expected = Math.round(way.rate * (1 - way.dropped)) * 2;
      let energy = 0;
      for (let i = 0; i + 1 < pcm.length; i += 2) energy += pcm.readInt16LE(i) ** 2;
      const rms = Math.sqrt(energy / Math.max(1, pcm.length / 2));
      // within one 20 ms frame of what is expected, and the tone still there (8000 peak: about 5700 RMS)
      if (result.status !== 0 || Math.abs(pcm.length - expected) > way.rate * 0.02 * 2 || rms < 4000 || rms > 7000) {
        problems.push(`decoding ${way.name}: exit ${result.status}, ${pcm.length} bytes (expected ${expected}), RMS ${rms.toFixed(0)}; ${String(result.stderr ?? '').trim().slice(0, 300)}`);
      }
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
  return problems;
}

function smokeTestWhisper(binary) {
  const result = spawnSync(binary, ['-h'], { encoding: 'utf8', timeout: 30_000 });
  return result.status === 0 && /usage/i.test(`${result.stdout}${result.stderr}`) ? [] : [`${path.basename(binary)} -h: exit ${result.status ?? result.signal}`];
}

// --- NOTICE.txt -------------------------------------------------------------------------------

/** A command as it is typed: the program on the first line, one option (with its value) a line. */
function commandLine(head, options) {
  const lines = [head.map(quote).join(' ')];
  for (let i = 0; i < options.length; i += 1) {
    lines.push(['-G', '-S', '-B'].includes(options[i]) ? `${options[i]} ${quote(options[++i])}` : quote(options[i]));
  }
  return lines.join(' \\\n      ');
}

function notice() {
  const ffmpegLine = commandLine([`MACOSX_DEPLOYMENT_TARGET=${MACOS_MIN}`, `../${FFMPEG.dir}/configure`], FFMPEG.configure);
  const whisperLine = commandLine([`MACOSX_DEPLOYMENT_TARGET=${MACOS_MIN}`, 'cmake', '-S', WHISPER.dir, '-B', 'build'], WHISPER.cmake);
  const programs = [
    ['ffmpeg', `${FFMPEG.name} ${FFMPEG.version}, cut down to reading audio recordings`, 'LGPL-2.1-or-later'],
    ['whisper-cli', `${WHISPER.name} ${WHISPER.version}`, 'MIT'],
    ['whisper-server', `${WHISPER.name} ${WHISPER.version}`, 'MIT'],
  ]
    .map(([name, what, licence]) => `  ${name.padEnd(16)} ${what.padEnd(52)} ${licence}`)
    .join('\n');
  const lgpl = fromArchive(FFMPEG, 'COPYING.LGPLv2.1').trimEnd();
  const mit = fromArchive(WHISPER, 'LICENSE').trimEnd();
  const permission = mit.slice(mit.indexOf('Permission is hereby granted'));
  const copyrightIn = (text, pattern) => text.slice(0, 4000).match(pattern)?.[1]?.trim() ?? '';
  const httplib = copyrightIn(fromArchive(WHISPER, 'examples/server/httplib.h'), /Copyright \(c\) ([^\n]*?)\.? All rights reserved/);
  const json = fromArchive(WHISPER, 'examples/json.hpp');
  const jsonCopyright = copyrightIn(json, /SPDX-FileCopyrightText: ([^\n<]*)/);
  const jsonVersion = copyrightIn(json, /version (\d+\.\d+\.\d+)/);
  const rule = (title) => `${title}\n${'='.repeat(title.length)}`;
  const ffmpegNotices = (JSON.parse(fs.readFileSync(stateFile(FFMPEG), 'utf8')).notices ?? []).map(({ file, text }) => `--- ${file} ---\n\n${text}`).join('\n\n');

  return `${rule('webssh speech tools: names, versions, licences and source')}

This folder holds three programs that webssh runs, each as a program of its own, to turn
speech into text on this Mac:

${programs}

They are built for Apple Silicon (arm64), macOS ${MACOS_MIN} or later, with Apple's clang from
Xcode, from the unmodified source releases below. Nothing else is linked into them; they load
only macOS's own libraries.


${rule(`1. ${FFMPEG.name} ${FFMPEG.version} (the program "ffmpeg")`)}

Licence: GNU Lesser General Public License, version 2.1 or (at your option) any later
version. Its full text is in part 3 below. This build includes no part of FFmpeg that is
under the GPL or that is not free (it was configured without --enable-gpl,
--enable-version3 and --enable-nonfree, and with --disable-arm-crc, which leaves out
libavutil/aarch64/crc.S, a file under the GPL) and no outside library.

FFmpeg is a trademark of Fabrice Bellard, originator of the FFmpeg project.
Website: https://ffmpeg.org

Source code. The program was built from exactly this source release, unmodified:

  ${FFMPEG.url}
  SHA-256 ${FFMPEG.sha256}
  (signed with the FFmpeg release key: ${FFMPEG.url}.asc)

The same release is in FFmpeg's git repository, https://git.ffmpeg.org/ffmpeg.git, as the
tag n${FFMPEG.version}; all releases are listed on https://ffmpeg.org/download.html.

Built with these commands (in an empty folder next to the unpacked source):

  ${ffmpegLine}
  make

A few of FFmpeg's files are under other free licences, which allow them in an LGPL program
as long as their notices are kept. These are the ones whose code is in this ffmpeg:

${ffmpegNotices}


${rule(`2. ${WHISPER.name} ${WHISPER.version} (the programs "whisper-cli" and "whisper-server")`)}

Licence: MIT (below). whisper.cpp includes ggml, by the same authors under the same licence.

Source code: ${WHISPER.url}
  SHA-256 ${WHISPER.sha256}
  git: https://github.com/ggml-org/whisper.cpp, tag v${WHISPER.version}

Built with these commands (next to the unpacked source):

  ${whisperLine}
  cmake --build build --target ${WHISPER.targets.join(' ')}
  strip -x build/bin/whisper-cli build/bin/whisper-server

--- whisper.cpp and ggml ---

${mit}

--- cpp-httplib (in whisper-server), https://github.com/yhirose/cpp-httplib ---

MIT License

Copyright (c) ${httplib}

${permission}

--- JSON for Modern C++ ${jsonVersion} (in whisper-server), https://github.com/nlohmann/json ---

MIT License

Copyright (c) ${jsonCopyright}

${permission}

--- miniaudio (https://miniaud.io) and stb_vorbis (https://github.com/nothings/stb) ---

Both are in whisper-cli and whisper-server, for reading audio files. Their authors
(David Reid; Sean Barrett) offer them as public domain or, where that is not recognised,
under the MIT No Attribution licence (miniaudio) and the MIT licence (stb_vorbis).


${rule('3. GNU Lesser General Public License, version 2.1 (for FFmpeg)')}

${lgpl}
`;
}

// --- main -------------------------------------------------------------------------------------

function main() {
  const cmake = preflight();
  for (const dir of [DOWNLOADS, WORK, LOGS, STATE, BIN]) fs.mkdirSync(dir, { recursive: true });
  const summary = [];
  for (const pkg of [FFMPEG, WHISPER]) {
    step(`${pkg.name} ${pkg.version}`);
    const recipe = recipeOf(pkg);
    let state = null;
    try {
      state = JSON.parse(fs.readFileSync(stateFile(pkg), 'utf8'));
    } catch {
      // never built, or the build did not finish
    }
    const kept = !FORCE && state?.recipe === recipe && pkg.outputs.every((name) => fs.existsSync(path.join(BIN, name)) && sha256File(path.join(BIN, name)) === state.files?.[name]);
    if (kept) {
      console.log(`  kept: built ${state.built} from the pinned release`);
    } else {
      // bin/ and the state file keep the last good build until the new one has passed every check.
      fs.rmSync(STAGE, { recursive: true, force: true });
      const started = Date.now();
      const { src, out, log } = pkg === FFMPEG ? buildFfmpeg(pkg) : buildWhisper(pkg, cmake);
      const problems = logProblems(log).map((line) => `build log: ${line}`);
      let notices = [];
      if (pkg === FFMPEG) {
        const licences = ffmpegLicences(src, out);
        for (const file of licences.gpl) problems.push(`GPL code in the program: ${file}`);
        for (const file of licences.unclear) problems.push(`a licence further down in ${file}: look at it, and keep its notice if it needs one`);
        notices = licences.notices;
        console.log(`  ${notices.length} files under other free licences, whose notices go into NOTICE.txt: ${notices.map((n) => n.file).join(', ')}`);
      } else {
        problems.push(...whisperLicences(src, out));
      }
      for (const name of pkg.outputs) {
        const file = path.join(STAGE, name);
        const checked = problemsOf(file, { m1Only: pkg === WHISPER });
        for (const problem of checked.problems) problems.push(`${name}: ${problem}`);
        for (const problem of pkg === FFMPEG ? smokeTestFfmpeg(file) : smokeTestWhisper(file)) problems.push(`${name}: ${problem}`);
        if (checked.weak.length > 0) console.log(`  ${name}: used only where macOS has them (linked weakly): ${checked.weak.join(', ')}`);
      }
      if (problems.length > 0) throw new Stop(`The new ${pkg.name} build may not ship, and bin/ was left as it was:\n${problems.map((p) => `  - ${p}`).join('\n')}\n(The sources, the build folder and the new programs are kept in ${WORK}.)`);
      fs.mkdirSync(BIN, { recursive: true });
      for (const name of pkg.outputs) fs.renameSync(path.join(STAGE, name), path.join(BIN, name));
      fs.writeFileSync(stateFile(pkg), `${JSON.stringify({ recipe, version: pkg.version, built: new Date().toISOString(), files: Object.fromEntries(pkg.outputs.map((name) => [name, sha256File(path.join(BIN, name))])), notices }, null, 2)}\n`);
      if (!KEEP) {
        for (const dir of [path.dirname(src), out, STAGE]) fs.rmSync(dir, { recursive: true, force: true });
      }
      console.log(`  built and checked in ${((Date.now() - started) / 1000).toFixed(0)} s`);
    }
    for (const name of pkg.outputs) {
      const file = path.join(BIN, name);
      const { libraries, problems } = problemsOf(file, { m1Only: false });
      if (problems.length > 0) throw new Stop(`${file}: ${problems.join('; ')}`);
      const names = libraries.map((lib) => (lib.startsWith('/System/Library/Frameworks/') ? lib.split('/')[4].replace(/\.framework$/, '') : path.basename(lib)));
      summary.push(`  ${name.padEnd(15)} ${megabytes(file).padStart(8)}   ${pkg.name} ${pkg.version}, ${kept ? 'kept' : 'built'}; loads ${names.join(', ')}`);
    }
  }

  step('NOTICE.txt');
  const text = notice();
  const noticeFile = path.join(BIN, 'NOTICE.txt');
  if (!fs.existsSync(noticeFile) || fs.readFileSync(noticeFile, 'utf8') !== text) fs.writeFileSync(noticeFile, text);
  console.log(`  ${(text.length / 1024).toFixed(0)} KB`);

  console.log(`\nspeech tools in ${BIN}:\n${summary.join('\n')}\n  NOTICE.txt`);
}

try {
  main();
} catch (err) {
  console.error(`\n${err instanceof Stop ? err.message : err.stack}`);
  process.exit(1);
}
