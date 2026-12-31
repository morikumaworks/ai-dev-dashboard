const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

// V8 lacks JScript's indexed COM property assignment.
const script = fs.readFileSync(__dirname + '/../windows/launch.js', 'ascii')
  .replace('http.Option(6) = false;', 'http.Option[6] = false;');
const body = '{"today":"","waiting":0,"groups":[],"plan":[],"active":[],"codex_running":0,"problems":0,"source":null}';
const wsl = '"C:\\Windows\\System32\\wsl.exe" -d Ubuntu-24.04 --exec ';

function run({args = [], reply = () => ({}), lock = '', chrome = 'HKCU', race = false, fail = false} = {}) {
  let now = 0, closed = false;
  const result = {runs: [], messages: [], probes: [], starts: [], holds: 0, keys: [], paths: [], aborts: [], waits: []};
  const shell = {
    ExpandEnvironmentStrings: s => s === '%TEMP%' ? 'tmp' : 'C:\\Windows',
    RegRead(key) {
      result.keys.push(key);
      if (!key.startsWith(chrome + '\\')) throw Error('missing');
      return 'C:\\Apps Dir\\chrome.exe';
    },
    Run(command, style, wait) {
      if (fail) throw Error('private path');
      result.runs.push([command, style, wait]);
      if (command === wsl + 'sleep 43200') result.holds++;
      if (command === wsl + 'systemctl --user start dev-dashboard') result.starts.push(now);
    },
    Popup(message, seconds, title) { result.messages.push([message, title, lock]); }
  };
  const files = {
    FileExists: p => p.endsWith('.lock') ? !!lock : (result.paths.push(p), !!chrome),
    DeleteFile() {
      if (lock === 'busy') throw Error('busy');
      lock = '';
    },
    CreateTextFile(p, overwrite) {
      if (lock || overwrite) throw Error('collision');
      lock = 'busy';
      return {Close() { closed = true; lock = race ? 'busy' : 'stale'; }};
    }
  };
  function ActiveXObject(name) {
    if (name === 'WScript.Shell') return shell;
    if (name === 'Scripting.FileSystemObject') return files;
    if (name !== 'WinHttp.WinHttpRequest.5.1') throw Error('unknown');
    return {
      Option: {}, Status: 200, ResponseText: body, type: 'application/json; charset=utf-8',
      Open(method, url, async) { this.request = [method, url, async]; },
      SetProxy(n) { this.proxy = n; },
      SetTimeouts(...times) { this.times = times; },
      Send() {
        result.probes.push([now, this.request, this.proxy, this.Option[6], this.times]);
        const response = reply(now);
        if (!response) throw Error('offline');
        Object.assign(this, response);
      },
      WaitForResponse(seconds) {
        result.waits.push(seconds);
        const delay = this.delay || 0;
        now += Math.min(delay, seconds * 1000);
        return delay <= seconds * 1000;
      },
      Abort() { result.aborts.push(now); },
      GetResponseHeader() { return this.type; }
    };
  }
  const WScript = {
    Arguments: {length: args.length, Item: i => args[i]},
    Sleep(ms) { now += ms; },
    Quit(code) { result.code = code; }
  };
  vm.runInNewContext(script, {ActiveXObject, WScript, Date: class {getTime() {return now;}}},
                     {timeout: 1000});
  for (const [cmd, style, wait] of result.runs) {
    assert.equal(wait, false);
    if (!cmd.includes('http://localhost:')) {
      assert.ok(cmd.startsWith(wsl));
      assert.equal(style, 0);
    }
  }
  if (result.probes.length) {
    assert.ok(closed);
    assert.equal(lock, race ? 'busy' : '');
  }
  return {...result, now};
}

test('ready, stale lock and Chrome registry fallback', () => {
  for (const chrome of ['HKCU', 'HKLM']) {
    const r = run({lock: 'stale', chrome});
    assert.equal(r.code, 0);
    const key = '\\Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\chrome.exe\\';
    assert.deepEqual(r.keys, chrome === 'HKCU' ? ['HKCU' + key] : ['HKCU' + key, 'HKLM' + key]);
    assert.deepEqual(r.paths, ['C:\\Apps Dir\\chrome.exe']);
    assert.deepEqual(r.probes, [[0, ['GET', 'http://127.0.0.1:8780/api/map', true],
      1, false, [2000, 2000, 2000, 5000]]]);
    assert.deepEqual(r.runs, [[wsl + 'sleep 43200', 0, false],
      ['"C:\\Apps Dir\\chrome.exe" --new-window http://localhost:8780/', 1, false]]);
  }
});

test('cold start retries and default browser', () => {
  const r = run({reply: t => t >= 10500 && {}, chrome: null, args: ['/port:8781']});
  assert.equal(r.code, 0);
  assert.deepEqual(r.starts, [0, 5000, 10000]);
  assert.equal(r.holds, 1);
  assert.equal(r.probes.length, 22);
  assert.equal(r.runs.at(-1)[0], 'http://localhost:8781/');
});

test('timeout', () => {
  const r = run({reply: () => null});
  assert.equal(r.code, 1);
  assert.equal(r.now, 60000);
  assert.equal(r.starts.length, 12);
  assert.equal(r.holds, 1);
  assert.deepEqual(r.messages, [['画面を用意できませんでした。少し待ってから、もう一度開いてください。', '開発状況', '']]);
});

test('foreign HTTP responses', () => {
  for (const response of [{ResponseText:'{}'}, {type:'text/html'}, {Status:404},
    {Status:302}, {ResponseText:'[' + body + ']'}, {ResponseText:body.replace('source','other')}]) {
    const r = run({reply: () => response});
    assert.equal(r.code, 2);
    assert.deepEqual(r.runs, []);
    assert.deepEqual(r.messages, [['番号8780をほかのアプリが使っているため、開けませんでした。', '開発状況', '']]);
  }
});

test('foreign response during startup', () => {
  const r = run({reply: t => t && {Status: 404}});
  assert.equal(r.code, 2);
  assert.equal(r.runs.length, 2);
});

test('busy', () => {
  const r = run({lock:'busy'});
  assert.equal(r.code, 3);
  assert.deepEqual([r.messages, r.runs, r.probes], [[], [], []]);
});

test('silent check', () => {
  for (const [reply, code] of [[()=>({}),0], [()=>null,1], [()=>({Status:302}),2]]) {
    const r = run({args:['/check'], reply});
    assert.equal(r.code, code);
    assert.deepEqual(r.messages, []);
    assert.ok(r.runs.every(x => x[1] === 0));
  }
});

test('invalid arguments', () => {
  for (const arg of ['/port:', '/port:0', '/port:-1', '/port:65536', '/port:1x', '/other']) {
    const r = run({args:[arg, '/check']});
    assert.equal(r.code, 1);
    assert.deepEqual([r.messages, r.runs, r.probes], [[], [], []]);
  }
});

test('unexpected failure releases lock before safe popup', () => {
  const r = run({fail:true});
  assert.equal(r.code, 1);
  assert.deepEqual(r.messages, [['開けませんでした。', '開発状況', '']]);
});

test('slow response times out at each start and at the deadline', () => {
  const r = run({reply: () => ({delay: Infinity})});
  const ticks = Array.from({length: 12}, (_, i) => (i + 1) * 5000);
  assert.equal(r.code, 1);
  assert.equal(r.now, 60000);
  assert.deepEqual(r.starts, ticks.slice(0, -1));
  assert.deepEqual(r.aborts, ticks);
  assert.equal(r.holds, 1);
});

test('remaining time limits the last request', () => {
  const r = run({reply: t => t < 58000 ? null : {delay: 3000}});
  assert.equal(r.now, 60000);
  assert.equal(r.code, 1);
  assert.equal(r.waits.at(-1), 2);
  assert.deepEqual(r.aborts, [60000]);
  assert.equal(r.holds, 1);
});

test('another launcher takes the lock after close', () => {
  const r = run({race: true});
  assert.equal(r.code, 0);
  assert.deepEqual(r.messages, []);
});
