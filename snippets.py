"""Готовые скрипты интеграции (логгер ошибок + статусы) под разные языки.

В шаблонах используются плейсхолдеры __API_KEY__ и __BASE_URL__.
"""

LANG_ORDER = ["py", "js", "web", "php", "go", "java", "cs", "rb", "lua", "sh", "ps"]

SNIPPETS: dict[str, dict[str, str]] = {}

SNIPPETS["py"] = {
    "title": "Python (боты, сайты Flask/Django/FastAPI, скрипты)",
    "file": "statuslog.py",
    "code": r'''# statuslog.py — положите рядом с проектом.
# Использование:  import statuslog; statuslog.install_error_hooks()
#   statuslog.report_error("текст", level="warning")   # ручная отправка
#   statuslog.report_status("maintenance", "Плановые работы")
import json, logging, os, platform, sys, threading, traceback, urllib.request

API_URL = "__BASE_URL__"
API_KEY = os.getenv("STATUS_API_KEY", "__API_KEY__")
RUNTIME = "python " + platform.python_version()
RELEASE = os.getenv("APP_RELEASE", "")      # версия, напр. "1.4.2"
ENVIRONMENT = os.getenv("APP_ENV", "")      # production / staging
USER = None                                  # statuslog.USER = {"id": "42"} — кто затронут


def _post(path, body, wait=False):
    def run():
        try:
            req = urllib.request.Request(
                API_URL + path, data=json.dumps(body).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass
    if wait:
        run()
    else:
        threading.Thread(target=run, daemon=True).start()


def report_error(message, stack="", level="error", context=None, wait=False):
    _post("/api/errors", {"message": str(message), "stack": stack, "level": level,
                          "context": context or {}, "runtime": RUNTIME,
                          "release": RELEASE, "environment": ENVIRONMENT, "user": USER}, wait)


def report_exception(exc, level="error", context=None, wait=False):
    stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    report_error(f"{type(exc).__name__}: {exc}", stack, level, context, wait)


def report_status(status, message=""):
    _post("/api/notify", {"status": status, "message": message})


class StatusLogHandler(logging.Handler):
    def emit(self, record):
        if record.levelno < logging.ERROR:
            return
        stack = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
        report_error(record.getMessage(), stack,
                     "fatal" if record.levelno >= logging.CRITICAL else "error",
                     {"logger": record.name})


def install_error_hooks():
    def excepthook(t, v, tb):
        report_error(f"{t.__name__}: {v}", "".join(traceback.format_exception(t, v, tb)), "fatal", wait=True)
        sys.__excepthook__(t, v, tb)

    def thread_hook(args):
        report_error(f"{args.exc_type.__name__}: {args.exc_value}",
                     "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)),
                     "error", {"thread": getattr(args.thread, "name", None)})

    sys.excepthook = excepthook
    threading.excepthook = thread_hook
    logging.getLogger().addHandler(StatusLogHandler())  # ловит logging.error/exception/critical и ошибки asyncio
''',
}

SNIPPETS["js"] = {
    "title": "Node.js 18+ (боты, сайты, API)",
    "file": "statuslog.js",
    "code": r'''// statuslog.js
// Использование: const log = require("./statuslog"); log.install();
//   log.reportError(err, "warning", { userId: 1 });  log.reportStatus("online", "Запущено");
const API_URL = "__BASE_URL__";
const API_KEY = process.env.STATUS_API_KEY || "__API_KEY__";

async function post(path, body) {
  try {
    await fetch(API_URL + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-API-Key": API_KEY },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(5000),
    });
  } catch (_) {}
}

function reportError(err, level = "error", context = {}) {
  const e = err instanceof Error ? err : new Error(String(err));
  return post("/api/errors", {
    message: `${e.name}: ${e.message}`, stack: e.stack || "", level, context,
    runtime: `node ${process.version}`,
    release: process.env.APP_RELEASE || "",
    environment: process.env.APP_ENV || process.env.NODE_ENV || "",
  });
}

const reportStatus = (status, message = "") => post("/api/notify", { status, message });

function install() {
  process.on("uncaughtException", async (e) => { await reportError(e, "fatal"); process.exit(1); });
  process.on("unhandledRejection", (r) => { reportError(r, "error", { type: "unhandledRejection" }); });
}

module.exports = { reportError, reportStatus, install };
''',
}

SNIPPETS["web"] = {
    "title": "Сайт (JavaScript в браузере)",
    "file": "statuslog-web.html",
    "code": r'''<!-- Вставьте перед </body>. Ловит window.onerror и необработанные Promise.
     ВНИМАНИЕ: ключ виден всем посетителям сайта. При спаме перевыпустите ключ в боте. -->
<script>
(function () {
  var API_URL = "__BASE_URL__/api/errors";
  var API_KEY = "__API_KEY__";
  var sent = 0;
  function send(message, stack, level, context) {
    if (sent++ >= 20) return; // лимит на одну загрузку страницы
    try {
      fetch(API_URL, {
        method: "POST", keepalive: true,
        headers: { "Content-Type": "application/json", "X-API-Key": API_KEY },
        body: JSON.stringify({
          message: String(message || "").slice(0, 1000),
          stack: String(stack || "").slice(0, 8000),
          level: level || "error",
          context: Object.assign({ url: location.href, ua: navigator.userAgent }, context || {}),
          runtime: "browser",
          release: window.APP_RELEASE || "",
          environment: window.APP_ENV || "",
          user: window.APP_USER || null
        })
      }).catch(function () {});
    } catch (e) {}
  }
  window.addEventListener("error", function (e) {
    send(e.message, e.error && e.error.stack, "error", { file: e.filename + ":" + e.lineno + ":" + e.colno });
  });
  window.addEventListener("unhandledrejection", function (e) {
    var r = e.reason;
    send(r && r.message ? r.message : String(r), r && r.stack, "error", { type: "unhandledrejection" });
  });
  window.statusReport = send; // statusReport("текст", "", "warning")
})();
</script>
''',
}

SNIPPETS["php"] = {
    "title": "PHP (сайты, WordPress, Laravel)",
    "file": "statuslog.php",
    "code": r'''<?php
// statuslog.php — require_once в начале index.php / wp-config.php / bootstrap.
// Ручная отправка: report_error("текст", "", "warning");  report_status("online", "ok");
const STATUS_API_URL = "__BASE_URL__";
define("STATUS_API_KEY", getenv("STATUS_API_KEY") ?: "__API_KEY__");

function status_post(string $path, array $body): void {
    $ch = curl_init(STATUS_API_URL . $path);
    curl_setopt_array($ch, [
        CURLOPT_POST => true, CURLOPT_RETURNTRANSFER => true, CURLOPT_TIMEOUT => 5,
        CURLOPT_HTTPHEADER => ["Content-Type: application/json", "X-API-Key: " . STATUS_API_KEY],
        CURLOPT_POSTFIELDS => json_encode($body, JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE),
    ]);
    curl_exec($ch);
    curl_close($ch);
}

function report_error(string $message, string $stack = "", string $level = "error", array $context = []): void {
    $context += ["url" => ($_SERVER["REQUEST_URI"] ?? "cli")];
    status_post("/api/errors", ["message" => $message, "stack" => $stack, "level" => $level,
                                "context" => $context, "runtime" => "php " . PHP_VERSION]);
}

function report_status(string $status, string $message = ""): void {
    status_post("/api/notify", ["status" => $status, "message" => $message]);
}

set_exception_handler(function (Throwable $e) {
    report_error(get_class($e) . ": " . $e->getMessage(), $e->getTraceAsString(), "fatal",
                 ["file" => $e->getFile() . ":" . $e->getLine()]);
    http_response_code(500);
    exit(1);
});

set_error_handler(function (int $no, string $str, string $file, int $line) {
    if (!(error_reporting() & $no)) return false;
    $warn = [E_WARNING, E_NOTICE, E_DEPRECATED, E_USER_WARNING, E_USER_NOTICE, E_USER_DEPRECATED];
    report_error($str, "$file:$line", in_array($no, $warn, true) ? "warning" : "error");
    return false;
});

register_shutdown_function(function () {
    $e = error_get_last();
    if ($e && in_array($e["type"], [E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR], true)) {
        report_error($e["message"], $e["file"] . ":" . $e["line"], "fatal");
    }
});
''',
}

SNIPPETS["go"] = {
    "title": "Go (сервисы, боты)",
    "file": "statuslog.go",
    "code": r'''// Пакет statuslog. Использование:
//   func main() { defer statuslog.Recover(); ... }
//   statuslog.ReportError("текст", "warning", nil)
package statuslog

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"runtime"
	"runtime/debug"
	"time"
)

var apiURL = "__BASE_URL__"
var apiKey = func() string {
	if v := os.Getenv("STATUS_API_KEY"); v != "" {
		return v
	}
	return "__API_KEY__"
}()

func post(path string, body map[string]any) {
	b, _ := json.Marshal(body)
	req, err := http.NewRequest("POST", apiURL+path, bytes.NewReader(b))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-API-Key", apiKey)
	c := http.Client{Timeout: 5 * time.Second}
	if r, err := c.Do(req); err == nil {
		r.Body.Close()
	}
}

func ReportError(msg, level string, ctx map[string]any) {
	post("/api/errors", map[string]any{
		"message": msg, "level": level, "stack": string(debug.Stack()),
		"context": ctx, "runtime": runtime.Version(),
	})
}

func ReportStatus(status, message string) {
	post("/api/notify", map[string]any{"status": status, "message": message})
}

// Recover — вызывайте через defer в main и в горутинах.
func Recover() {
	if r := recover(); r != nil {
		ReportError(fmt.Sprint(r), "fatal", nil)
		panic(r)
	}
}
''',
}

SNIPPETS["java"] = {
    "title": "Java / Kotlin (Minecraft-плагины Bukkit/Spigot/Paper, сервисы)",
    "file": "StatusLog.java",
    "code": r'''// Java 11+. Положите в пакет плагина.
// Minecraft-плагин:
//   onEnable():  StatusLog.runtime = "paper " + getServer().getVersion();
//                StatusLog.install();
//                getLogger().addHandler(StatusLog.logHandler());   // все SEVERE уйдут в бота
//   Ручная отправка: StatusLog.reportError(e);   StatusLog.reportStatus("online", "Плагин запущен");
import java.io.PrintWriter;
import java.io.StringWriter;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.logging.Handler;
import java.util.logging.Level;
import java.util.logging.LogRecord;

public final class StatusLog {
    private static final String API_URL = "__BASE_URL__";
    private static final String API_KEY = System.getenv("STATUS_API_KEY") != null
            ? System.getenv("STATUS_API_KEY") : "__API_KEY__";
    public static volatile String runtime = "java " + System.getProperty("java.version");
    private static final HttpClient HTTP = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5)).build();

    private StatusLog() {}

    private static String esc(String s) {
        if (s == null) return "";
        StringBuilder b = new StringBuilder();
        for (char c : s.toCharArray()) {
            switch (c) {
                case '"': b.append("\\\""); break;
                case '\\': b.append("\\\\"); break;
                case '\n': b.append("\\n"); break;
                case '\r': b.append("\\r"); break;
                case '\t': b.append("\\t"); break;
                default:
                    if (c < 0x20) b.append(String.format("\\u%04x", (int) c)); else b.append(c);
            }
        }
        return b.toString();
    }

    private static void post(String path, String json, boolean wait) {
        try {
            HttpRequest req = HttpRequest.newBuilder(URI.create(API_URL + path))
                    .timeout(Duration.ofSeconds(5))
                    .header("Content-Type", "application/json")
                    .header("X-API-Key", API_KEY)
                    .POST(HttpRequest.BodyPublishers.ofString(json)).build();
            if (wait) HTTP.send(req, HttpResponse.BodyHandlers.discarding());
            else HTTP.sendAsync(req, HttpResponse.BodyHandlers.discarding());
        } catch (Exception ignored) {}
    }

    private static String stackOf(Throwable t) {
        StringWriter sw = new StringWriter();
        t.printStackTrace(new PrintWriter(sw));
        return sw.toString();
    }

    public static void reportError(String message, String stack, String level, boolean wait) {
        post("/api/errors", "{\"message\":\"" + esc(message) + "\",\"stack\":\"" + esc(stack)
                + "\",\"level\":\"" + esc(level) + "\",\"runtime\":\"" + esc(runtime) + "\"}", wait);
    }

    public static void reportError(Throwable t) {
        reportError(t.getClass().getName() + ": " + t.getMessage(), stackOf(t), "error", false);
    }

    public static void reportStatus(String status, String message) {
        post("/api/notify", "{\"status\":\"" + esc(status) + "\",\"message\":\"" + esc(message) + "\"}", false);
    }

    public static void install() {
        Thread.UncaughtExceptionHandler prev = Thread.getDefaultUncaughtExceptionHandler();
        Thread.setDefaultUncaughtExceptionHandler((th, e) -> {
            reportError(e.getClass().getName() + ": " + e.getMessage(), stackOf(e), "fatal", true);
            if (prev != null) prev.uncaughtException(th, e);
        });
    }

    public static Handler logHandler() {
        return new Handler() {
            @Override public void publish(LogRecord r) {
                if (r.getLevel().intValue() < Level.SEVERE.intValue()) return;
                String st = r.getThrown() != null ? stackOf(r.getThrown()) : "";
                StatusLog.reportError(String.valueOf(r.getMessage()), st, "error", false);
            }
            @Override public void flush() {}
            @Override public void close() {}
        };
    }
}
''',
}

SNIPPETS["cs"] = {
    "title": "C# / .NET (сервисы, Unity-серверы, боты)",
    "file": "StatusLog.cs",
    "code": r'''// .NET 6+. Использование: StatusLog.Install();  await StatusLog.ReportError(ex);
using System;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;

public static class StatusLog
{
    const string ApiUrl = "__BASE_URL__";
    static readonly string ApiKey = Environment.GetEnvironmentVariable("STATUS_API_KEY") ?? "__API_KEY__";
    static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(5) };

    static async Task Post(string path, object body)
    {
        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, ApiUrl + path)
            {
                Content = new StringContent(JsonSerializer.Serialize(body), Encoding.UTF8, "application/json")
            };
            req.Headers.Add("X-API-Key", ApiKey);
            (await Http.SendAsync(req)).Dispose();
        }
        catch { }
    }

    public static Task ReportError(Exception e, string level = "error", object? context = null) =>
        Post("/api/errors", new
        {
            message = $"{e.GetType().Name}: {e.Message}",
            stack = e.ToString(),
            level,
            context = context ?? new { },
            runtime = $".NET {Environment.Version}"
        });

    public static Task ReportStatus(string status, string message = "") =>
        Post("/api/notify", new { status, message });

    public static void Install()
    {
        AppDomain.CurrentDomain.UnhandledException += (_, a) =>
        {
            if (a.ExceptionObject is Exception e) ReportError(e, "fatal").Wait(5000);
        };
        TaskScheduler.UnobservedTaskException += (_, a) => { ReportError(a.Exception, "error"); a.SetObserved(); };
    }
}
''',
}

SNIPPETS["rb"] = {
    "title": "Ruby (Rails, Sinatra, скрипты)",
    "file": "status_log.rb",
    "code": r'''# status_log.rb — require "./status_log" в начале приложения.
# Ручная отправка: StatusLog.report_error(e, level: "warning")
require "net/http"
require "json"
require "uri"

module StatusLog
  API_URL = "__BASE_URL__"
  API_KEY = ENV["STATUS_API_KEY"] || "__API_KEY__"

  def self.post(path, body)
    uri = URI(API_URL + path)
    Net::HTTP.start(uri.host, uri.port, use_ssl: uri.scheme == "https", open_timeout: 5, read_timeout: 5) do |http|
      req = Net::HTTP::Post.new(uri, "Content-Type" => "application/json", "X-API-Key" => API_KEY)
      req.body = body.to_json
      http.request(req)
    end
  rescue StandardError
    nil
  end

  def self.report_error(err, level: "error", context: {})
    err = StandardError.new(err.to_s) unless err.is_a?(Exception)
    post("/api/errors", message: "#{err.class}: #{err.message}", stack: (err.backtrace || []).join("\n"),
                        level: level, context: context, runtime: "ruby #{RUBY_VERSION}")
  end

  def self.report_status(status, message = "")
    post("/api/notify", status: status, message: message)
  end
end

at_exit do
  e = $!
  StatusLog.report_error(e, level: "fatal") if e && !e.is_a?(SystemExit)
end
''',
}

SNIPPETS["lua"] = {
    "title": "Lua (FiveM / RedM серверные ресурсы)",
    "file": "statuslog.lua",
    "code": r'''-- server-скрипт ресурса FiveM (добавьте в fxmanifest: server_script "statuslog.lua").
-- Ключ можно вынести в server.cfg:  set status_api_key "svc_..."
-- Использование:
--   AddEventHandler("myEvent", function(...) SafeCall(handler, ...) end)
--   ReportError("текст", nil, "warning")
local API_URL = "__BASE_URL__"
local API_KEY = GetConvar("status_api_key", "__API_KEY__")

local function post(path, body)
    PerformHttpRequest(API_URL .. path, function() end, "POST", json.encode(body),
        { ["Content-Type"] = "application/json", ["X-API-Key"] = API_KEY })
end

function ReportError(message, stack, level, context)
    post("/api/errors", {
        message = tostring(message), stack = stack or debug.traceback("", 2),
        level = level or "error", context = context or {}, runtime = "fivem lua",
    })
end

function ReportStatus(status, message)
    post("/api/notify", { status = status, message = message or "" })
end

function SafeCall(fn, ...)
    local ok, err = xpcall(fn, function(e) return debug.traceback(tostring(e), 2) end, ...)
    if not ok then ReportError(tostring(err):match("^[^\n]*"), err) end
    return ok
end
''',
}

SNIPPETS["sh"] = {
    "title": "Bash / cron (VPS-серверы, systemd, скрипты бэкапов)",
    "file": "statuslog.sh",
    "code": r'''#!/usr/bin/env bash
# source ./statuslog.sh
# Использование:
#   report_error "Диск заполнен" "df -h output" warning
#   run_monitored /opt/backup.sh          # при ненулевом коде выхода уйдёт ошибка с хвостом вывода
#   (опционально) set -E в скрипте — тогда сработает trap ERR
STATUS_API_URL="__BASE_URL__"
STATUS_API_KEY="${STATUS_API_KEY:-__API_KEY__}"

_json_str() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\t/\\t/g' -e 's/\r//g' \
    | awk 'BEGIN{ORS=""} NR>1{print "\\n"} {print}'
}

report_error() { # message [stack] [level]
  curl -fsS -m 5 -X POST "$STATUS_API_URL/api/errors" \
    -H "Content-Type: application/json" -H "X-API-Key: $STATUS_API_KEY" \
    -d "{\"message\":\"$(_json_str "$1")\",\"stack\":\"$(_json_str "${2:-}")\",\"level\":\"${3:-error}\",\"runtime\":\"bash ${BASH_VERSION}\",\"context\":{\"host\":\"$(hostname)\"}}" \
    >/dev/null 2>&1 || true
}

report_status() { # status [message]
  curl -fsS -m 5 -X POST "$STATUS_API_URL/api/notify" \
    -H "Content-Type: application/json" -H "X-API-Key: $STATUS_API_KEY" \
    -d "{\"status\":\"$(_json_str "$1")\",\"message\":\"$(_json_str "${2:-}")\"}" >/dev/null 2>&1 || true
}

run_monitored() {
  local out rc
  out="$("$@" 2>&1)"; rc=$?
  if [ $rc -ne 0 ]; then
    report_error "Command failed (exit $rc): $*" "$(printf '%s' "$out" | tail -n 40)" error
  fi
  printf '%s\n' "$out"
  return $rc
}

trap 'report_error "Script failed at line $LINENO" "" fatal' ERR
''',
}

SNIPPETS["ps"] = {
    "title": "PowerShell (Windows-серверы, задачи планировщика)",
    "file": "statuslog.ps1",
    "code": r'''# . .\statuslog.ps1
# Использование: Send-StatusError "текст" "стек" "warning";  Send-Status "online" "ok"
$StatusApiUrl = "__BASE_URL__"
$StatusApiKey = if ($env:STATUS_API_KEY) { $env:STATUS_API_KEY } else { "__API_KEY__" }

function Send-StatusRequest([string]$Path, [hashtable]$Body) {
    try {
        $json = $Body | ConvertTo-Json -Depth 5
        Invoke-RestMethod -Method Post -Uri "$StatusApiUrl$Path" -Headers @{ "X-API-Key" = $StatusApiKey } `
            -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec 5 | Out-Null
    } catch {}
}

function Send-StatusError([string]$Message, [string]$Stack = "", [string]$Level = "error") {
    Send-StatusRequest "/api/errors" @{ message = $Message; stack = $Stack; level = $Level
        runtime = "powershell $($PSVersionTable.PSVersion)"; context = @{ host = $env:COMPUTERNAME } }
}

function Send-Status([string]$Status, [string]$Message = "") {
    Send-StatusRequest "/api/notify" @{ status = $Status; message = $Message }
}

trap { Send-StatusError $_.Exception.Message $_.ScriptStackTrace "fatal"; break }
''',
}


def render_snippet(lang: str, api_key: str, base_url: str) -> str:
    """Подставляет API-ключ и базовый URL в шаблон."""
    return SNIPPETS[lang]["code"].replace("__API_KEY__", api_key).replace("__BASE_URL__", base_url.rstrip("/"))
