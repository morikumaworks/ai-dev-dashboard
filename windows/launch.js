// DevDashboard launcher
var port = 8780;
var fields = ["today", "waiting", "groups", "plan", "active", "codex_running", "problems", "source"];
var check = false;
var shell, fs;
var message = "\u958b\u3051\u307e\u305b\u3093\u3067\u3057\u305f\u3002";
var deadline = new Date().getTime() + 60000;

function probe(until) {
    var http = new ActiveXObject("WinHttp.WinHttpRequest.5.1");
    http.Open("GET", "http://127.0.0.1:" + port + "/api/map", true);
    http.SetProxy(1);
    http.Option(6) = false; // WinHttpRequestOption_EnableRedirects
    http.SetTimeouts(2000, 2000, 2000, 5000);
    var body, type, i;
    try {
        http.Send();
        var seconds = Math.floor((until - new Date().getTime()) / 1000);
        if (!http.WaitForResponse(Math.max(0, Math.min(5, seconds)))) {
            http.Abort();
            return 1;
        }
        if (http.Status != 200) return 2;
        body = http.ResponseText;
    } catch (offline) {
        return 1;
    }
    try {
        type = http.GetResponseHeader("Content-Type");
    } catch (missing) {
        return 2;
    }
    if (!/^application\/json\s*(;|$)/i.test(type) || body.charAt(0) != "{") return 2;
    for (i = 0; i < fields.length; i++) {
        if (!new RegExp('"' + fields[i] + '"\\s*:').test(body)) return 2;
    }
    return 0;
}

function browse() {
    var url = "http://localhost:" + port + "/";
    var roots = ["HKCU", "HKLM"];
    var key = "\\Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\chrome.exe\\";
    var i, path;
    for (i = 0; i < roots.length; i++) {
        try {
            path = shell.RegRead(roots[i] + key);
        } catch (missing) {
            continue;
        }
        if (fs.FileExists(path)) {
            shell.Run('"' + path + '" --new-window ' + url, 1, false);
            return;
        }
    }
    shell.Run(url, 1, false);
}

function launch() {
    var wsl = '"' + shell.ExpandEnvironmentStrings("%SystemRoot%") +
        '\\System32\\wsl.exe" -d Ubuntu-24.04 --exec ';
    var held = false, nextStart = 0, state, now;
    while (new Date().getTime() < deadline) {
        var started = new Date().getTime();
        state = probe(nextStart > started ? Math.min(nextStart, deadline) : deadline);
        if (state == 2) {
            message = "\u756a\u53f7" + port + "\u3092\u307b\u304b\u306e\u30a2\u30d7\u30ea\u304c\u4f7f\u3063\u3066\u3044\u308b\u305f\u3081\u3001\u958b\u3051\u307e\u305b\u3093\u3067\u3057\u305f\u3002";
            return 2;
        }
        now = new Date().getTime();
        if (now >= deadline) break;
        if (!held) {
            shell.Run(wsl + "sleep 43200", 0, false);
            held = true;
        }
        if (state == 0) {
            if (!check) browse();
            return 0;
        }
        if (now >= nextStart) {
            shell.Run(wsl + "systemctl --user start dev-dashboard", 0, false);
            nextStart = now + 5000;
        }
        var pause = Math.min(started + 500, nextStart, deadline) - new Date().getTime();
        if (pause > 0) WScript.Sleep(pause);
    }
    message = "\u753b\u9762\u3092\u7528\u610f\u3067\u304d\u307e\u305b\u3093\u3067\u3057\u305f\u3002\u5c11\u3057\u5f85\u3063\u3066\u304b\u3089\u3001\u3082\u3046\u4e00\u5ea6\u958b\u3044\u3066\u304f\u3060\u3055\u3044\u3002";
    return 1;
}

function main() {
    var i, arg, invalid = false;
    for (i = 0; i < WScript.Arguments.length; i++) {
        arg = WScript.Arguments.Item(i);
        if (arg == "/check") check = true;
        else if (/^\/port:[0-9]+$/.test(arg)) {
            port = Number(arg.substr(6));
            if (port < 1 || port > 65535) invalid = true;
        } else invalid = true;
    }
    if (invalid) return 1;

    fs = new ActiveXObject("Scripting.FileSystemObject");
    var file = shell.ExpandEnvironmentStrings("%TEMP%") + "\\DevDashboard.lock";
    var lock;
    try {
        if (fs.FileExists(file)) fs.DeleteFile(file);
        lock = fs.CreateTextFile(file, false);
    } catch (busy) {
        if (fs.FileExists(file)) return 3;
        throw busy;
    }
    try {
        return launch();
    } finally {
        try {
            lock.Close();
            fs.DeleteFile(file);
        } catch (cleanup) {
            // Another launcher may already own the file.
        }
    }
}

var code = 1;
try {
    shell = new ActiveXObject("WScript.Shell");
    code = main();
} catch (unexpected) {
    code = 1;
}
if (!check && shell && (code == 1 || code == 2)) {
    try {
        shell.Popup(message, 0, "\u958b\u767a\u72b6\u6cc1", 48);
    } catch (unavailable) {
        // Never expose exception details.
    }
}
WScript.Quit(code);
