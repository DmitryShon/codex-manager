import AppKit
import Foundation
import WebKit

// MARK: - Models

struct OverviewResponse: Decodable {
    let ok: Bool
    let active_alias: String?
    let accounts: [AccountSummary]
    let router: RouterSummary?
    let active_jobs: Int?
}

struct AccountSummary: Decodable {
    let alias: String
    let email: String
    let status: String?
    let plan_type: String?
    let quota_5h_used_pct: Double?
    let quota_weekly_used_pct: Double?
    let in_cooldown: Bool?
    let is_active: Bool?
    let proxy_info: ProxyInfo?
}

struct ProxyInfo: Decodable {
    let country: String?
    let country_flag: String?
    let verdict: String?
    let openai_latency_ms: Int?
}

struct RouterSummary: Decodable {
    let running: Bool
    let host: String
    let port: Int
    let active_alias: String?
    let fail_closed: Bool?
}

struct SwitchResponse: Decodable {
    let ok: Bool
    let status: String
    let alias: String
    let warning_reason: String?
    let message: String?
}

// MARK: - Backend Process Controller

final class BackendController {
    /// Dedicated URLSession that bypasses system PAC/HTTP proxies for 127.0.0.1 calls.
    /// Prevents deadlock when macOS PAC points to http://127.0.0.1:8787/proxy.pac during startup.
    static let directSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        cfg.urlCache = nil
        return URLSession(configuration: cfg)
    }()

    let apiPort: Int
    let routerPortOverride: Int?
    let dataDirOverride: String?
    let dataRoot: URL
    let runtimeDir: URL
    let isStandalone: Bool

    private var process: Process?
    private var startedByUs = false

    var baseURL: URL {
        URL(string: "http://127.0.0.1:\(apiPort)")!
    }

    private var bundledAppPayload: URL? {
        guard let resURL = Bundle.main.resourceURL else { return nil }
        let candidate = resURL.appendingPathComponent("app", isDirectory: true)
        let pyproject = candidate.appendingPathComponent("pyproject.toml")
        return FileManager.default.fileExists(atPath: pyproject.path) ? candidate : nil
    }

    init() {
        let env = ProcessInfo.processInfo.environment
        let fm = FileManager.default
        self.apiPort = Int(env["CODEX_MGR_API_PORT"] ?? "") ?? 8787
        if let rp = env["CODEX_MGR_ROUTER_PORT"], let parsed = Int(rp) {
            self.routerPortOverride = parsed
        } else {
            self.routerPortOverride = nil
        }
        self.dataDirOverride = env["CODEX_MGR_DATA_DIR"]

        let forceStandalone = (env["CODEX_MGR_STANDALONE"] == "1")
        let homeDir = fm.homeDirectoryForCurrentUser
        let hasBundledPayload: Bool = {
            guard let resURL = Bundle.main.resourceURL else { return false }
            let pyproject = resURL
                .appendingPathComponent("app", isDirectory: true)
                .appendingPathComponent("pyproject.toml")
            return fm.fileExists(atPath: pyproject.path)
        }()

        // 1. Explicit env override
        if !forceStandalone,
           let envDir = env["CODEX_MGR_PROJECT_DIR"] ?? env["CODEX_MGR_HOME"],
           !envDir.isEmpty {
            let url = URL(fileURLWithPath: envDir, isDirectory: true)
            let hasDirectVenv = fm.isExecutableFile(atPath: url.appendingPathComponent(".venv/bin/codex-mgr").path)
            let hasStandaloneRuntime = fm.fileExists(atPath: url.appendingPathComponent("runtime/app", isDirectory: true).path)
            if hasDirectVenv {
                self.dataRoot = url
                self.runtimeDir = url
                self.isStandalone = false
                return
            }
            if hasStandaloneRuntime || hasBundledPayload {
                self.dataRoot = url
                self.runtimeDir = url.appendingPathComponent("runtime/app", isDirectory: true)
                self.isStandalone = true
                return
            }
            self.dataRoot = url
            self.runtimeDir = url
            self.isStandalone = false
            return
        }

        // 2. Running directly from <repo>/dist/CodexManager.app (local dev mode)
        if !forceStandalone {
            let appURL = Bundle.main.bundleURL
            let repoCandidate = appURL.deletingLastPathComponent().deletingLastPathComponent()
            if fm.isExecutableFile(atPath: repoCandidate.appendingPathComponent(".venv/bin/codex-mgr").path) {
                self.dataRoot = repoCandidate
                self.runtimeDir = repoCandidate
                self.isStandalone = false
                return
            }
        }

        let appSupport = homeDir.appendingPathComponent("Library/Application Support/CodexManager", isDirectory: true)
        let appSupportHasDB = fm.fileExists(atPath: appSupport.appendingPathComponent("data/vault.db").path)
        let isInstalledInApplications = Bundle.main.bundleURL.path.hasPrefix("/Applications/")

        // 3. Standalone DMG installation takes precedence over ~/.config/codex-mgr/home
        // when installed in /Applications or when standalone data/vault.db already exists.
        // Prevents /Applications/CodexManager.app from silently jumping to a stale repo DB after updates.
        if !forceStandalone && hasBundledPayload && (isInstalledInApplications || appSupportHasDB) {
            self.dataRoot = appSupport
            self.runtimeDir = appSupport.appendingPathComponent("runtime/app", isDirectory: true)
            self.isStandalone = true
            return
        }

        // 4. Saved home pointer (~/.config/codex-mgr/home) pointing to a repo checkout with .venv
        if !forceStandalone {
            let ptrFile = homeDir.appendingPathComponent(".config/codex-mgr/home")
            if let raw = try? String(contentsOf: ptrFile, encoding: .utf8) {
                let saved = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                if !saved.isEmpty {
                    let savedURL = URL(fileURLWithPath: saved, isDirectory: true)
                    if fm.isExecutableFile(atPath: savedURL.appendingPathComponent(".venv/bin/codex-mgr").path) {
                        self.dataRoot = savedURL
                        self.runtimeDir = savedURL
                        self.isStandalone = false
                        return
                    }
                }
            }
        }

        // 5. Fallback standalone DMG installation -> ~/Library/Application Support/CodexManager
        self.dataRoot = appSupport
        self.runtimeDir = appSupport.appendingPathComponent("runtime/app", isDirectory: true)
        self.isStandalone = true
    }

    private func enrichedEnvironment() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let runtimeBin = dataRoot.appendingPathComponent("runtime/bin").path
        let extraPaths = [
            runtimeBin,
            "\(home)/.local/bin",
            "\(home)/.cargo/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
        let existingPath = env["PATH"] ?? ""
        let parts = existingPath.split(separator: ":").map(String.init)
        var merged: [String] = []
        for p in extraPaths + parts {
            if !p.isEmpty && !merged.contains(p) {
                merged.append(p)
            }
        }
        env["PATH"] = merged.joined(separator: ":")
        env["CODEX_MGR_HOME"] = dataRoot.path
        // Strip inherited launchctl/shell proxy vars so the local API server itself never loops through its own router
        for key in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"] {
            env.removeValue(forKey: key)
        }
        let skillCandidate = runtimeDir.appendingPathComponent("skill/SKILL.md")
        if FileManager.default.fileExists(atPath: skillCandidate.path) {
            env["CODEX_MGR_SKILL_SOURCE"] = skillCandidate.path
        } else if let bundled = bundledAppPayload {
            env["CODEX_MGR_SKILL_SOURCE"] = bundled.appendingPathComponent("skill/SKILL.md").path
        }
        return env
    }

    private func findUvBinary() -> URL? {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser.path
        let candidates = [
            dataRoot.appendingPathComponent("runtime/bin/uv").path,
            "\(home)/.local/bin/uv",
            "\(home)/.cargo/bin/uv",
            "/opt/homebrew/bin/uv",
            "/usr/local/bin/uv",
        ]
        for path in candidates {
            if fm.isExecutableFile(atPath: path) {
                return URL(fileURLWithPath: path)
            }
        }
        return nil
    }

    private func runSyncCommand(executable: String, arguments: [String], cwd: URL, env: [String: String], logHandle: FileHandle?) -> Int32 {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = arguments
        proc.currentDirectoryURL = cwd
        proc.environment = env
        if let fh = logHandle {
            proc.standardOutput = fh
            proc.standardError = fh
        }
        do {
            try proc.run()
            proc.waitUntilExit()
            return proc.terminationStatus
        } catch {
            return -1
        }
    }

    private func bootstrapStandaloneIfNeeded(logHandle: FileHandle?, onStatus: @escaping (String) -> Void) -> String? {
        let fm = FileManager.default
        guard let payload = bundledAppPayload else {
            return "Внутри CodexManager.app отсутствуют встроенные ресурсы приложения (Resources/app)."
        }

        do {
            try fm.createDirectory(at: dataRoot, withIntermediateDirectories: true)
            try fm.createDirectory(at: dataRoot.appendingPathComponent("data", isDirectory: true), withIntermediateDirectories: true)
            try fm.createDirectory(at: runtimeDir, withIntermediateDirectories: true)
        } catch {
            return "Не удалось создать папку данных \(dataRoot.path): \(error.localizedDescription)"
        }

        let bundledRev = (try? String(contentsOf: payload.appendingPathComponent("BUNDLE_REV"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? "unknown"
        let installedRev = (try? String(contentsOf: runtimeDir.appendingPathComponent("BUNDLE_REV"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let venvBinary = runtimeDir.appendingPathComponent(".venv/bin/codex-mgr")

        if installedRev == bundledRev && fm.isExecutableFile(atPath: venvBinary.path) {
            return nil
        }

        DispatchQueue.main.async {
            onStatus("Первая настройка CodexManager (~15–20 сек): копирование файлов...")
        }

        // Sync payload files into runtimeDir (preserving existing .venv for fast upgrades)
        let copyItems = ["pyproject.toml", "uv.lock", ".env.example", "skill", "src"]
        for name in copyItems {
            let src = payload.appendingPathComponent(name)
            guard fm.fileExists(atPath: src.path) else { continue }
            let dst = runtimeDir.appendingPathComponent(name)
            if fm.fileExists(atPath: dst.path) {
                try? fm.removeItem(at: dst)
            }
            do {
                try fm.copyItem(at: src, to: dst)
            } catch {
                return "Не удалось скопировать \(name): \(error.localizedDescription)"
            }
        }

        var env = enrichedEnvironment()
        var uvBin = findUvBinary()

        if uvBin == nil {
            DispatchQueue.main.async {
                onStatus("Первая настройка CodexManager: установка менеджера пакетов uv...")
            }
            let runtimeBinDir = dataRoot.appendingPathComponent("runtime/bin", isDirectory: true)
            try? fm.createDirectory(at: runtimeBinDir, withIntermediateDirectories: true)
            var installEnv = env
            installEnv["UV_INSTALL_DIR"] = runtimeBinDir.path
            installEnv["UV_NO_MODIFY_PATH"] = "1"
            let rc = runSyncCommand(
                executable: "/bin/sh",
                arguments: ["-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"],
                cwd: dataRoot,
                env: installEnv,
                logHandle: logHandle
            )
            if rc != 0 {
                return "Не удалось установить uv автоматически (требуется интернет при первом запуске). Установите uv командой `brew install uv` и откройте CodexManager заново."
            }
            uvBin = findUvBinary()
            env = enrichedEnvironment()
        }

        guard let resolvedUv = uvBin else {
            return "Не найден бинарник uv. Установите uv (`brew install uv`) и перезапустите CodexManager."
        }

        DispatchQueue.main.async {
            onStatus("Первая настройка CodexManager: установка Python 3.13 и зависимостей (~15–20 сек)...")
        }
        let syncRc = runSyncCommand(
            executable: resolvedUv.path,
            arguments: ["sync", "--frozen", "--no-dev"],
            cwd: runtimeDir,
            env: env,
            logHandle: logHandle
        )
        if syncRc != 0 || !fm.isExecutableFile(atPath: venvBinary.path) {
            return "Ошибка установки Python-окружения (см. ~/Library/Logs/CodexManager.log)."
        }

        try? bundledRev.write(to: runtimeDir.appendingPathComponent("BUNDLE_REV"), atomically: true, encoding: .utf8)
        return nil
    }

    func checkHealthSync(timeout: TimeInterval = 1.0) -> Bool {
        let url = baseURL.appendingPathComponent("api/health")
        var req = URLRequest(url: url)
        req.timeoutInterval = timeout
        let sem = DispatchSemaphore(value: 0)
        var healthy = false
        let task = BackendController.directSession.dataTask(with: req) { data, resp, _ in
            if let http = resp as? HTTPURLResponse, http.statusCode == 200, data != nil {
                healthy = true
            }
            sem.signal()
        }
        task.resume()
        _ = sem.wait(timeout: .now() + timeout + 0.3)
        return healthy
    }

    func startIfNeeded(
        onStatus: @escaping (String) -> Void,
        completion: @escaping (Bool, String?) -> Void
    ) {
        DispatchQueue.global(qos: .userInitiated).async {
            if self.checkHealthSync(timeout: 0.8) {
                DispatchQueue.main.async { completion(true, nil) }
                return
            }

            let logDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs")
            try? FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
            let logFile = logDir.appendingPathComponent("CodexManager.log")
            if !FileManager.default.fileExists(atPath: logFile.path) {
                FileManager.default.createFile(atPath: logFile.path, contents: nil)
            }
            let logHandle = try? FileHandle(forWritingTo: logFile)
            logHandle?.seekToEndOfFile()

            if self.isStandalone {
                if let err = self.bootstrapStandaloneIfNeeded(logHandle: logHandle, onStatus: onStatus) {
                    DispatchQueue.main.async { completion(false, err) }
                    return
                }
            }

            let binary = self.runtimeDir.appendingPathComponent(".venv/bin/codex-mgr")
            guard FileManager.default.isExecutableFile(atPath: binary.path) else {
                DispatchQueue.main.async {
                    completion(false, "Не найден бинарник \(binary.path). Убедитесь, что окружение установлено через uv.")
                }
                return
            }

            DispatchQueue.main.async {
                onStatus("Запуск локального сервера CodexManager...")
            }

            let proc = Process()
            proc.executableURL = binary
            proc.currentDirectoryURL = self.dataRoot
            proc.environment = self.enrichedEnvironment()

            var args = ["serve", "--host", "127.0.0.1", "--port", "\(self.apiPort)"]
            if let rp = self.routerPortOverride {
                args += ["--router-port", "\(rp)"]
            }
            if let dd = self.dataDirOverride, !dd.isEmpty {
                args += ["--data-dir", dd]
            }
            proc.arguments = args

            if let fh = logHandle {
                proc.standardOutput = fh
                proc.standardError = fh
            }

            do {
                try proc.run()
                self.process = proc
                self.startedByUs = true
            } catch {
                DispatchQueue.main.async {
                    completion(false, "Не удалось запустить codex-mgr serve: \(error.localizedDescription)")
                }
                return
            }

            let deadline = Date().addingTimeInterval(20.0)
            while Date() < deadline {
                if !proc.isRunning {
                    DispatchQueue.main.async {
                        completion(false, "Сервер codex-mgr завершился при старте (см. ~/Library/Logs/CodexManager.log).")
                    }
                    return
                }
                if self.checkHealthSync(timeout: 0.7) {
                    DispatchQueue.main.async { completion(true, nil) }
                    return
                }
                Thread.sleep(forTimeInterval: 0.2)
            }

            DispatchQueue.main.async {
                completion(false, "Таймаут ожидания локального API на 127.0.0.1:\(self.apiPort).")
            }
        }
    }

    func stop() {
        guard startedByUs, let proc = process, proc.isRunning else { return }
        proc.terminate()
        let deadline = Date().addingTimeInterval(2.5)
        while proc.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if proc.isRunning {
            kill(proc.processIdentifier, SIGKILL)
        }
        process = nil
        startedByUs = false
    }
}

// MARK: - App Delegate

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, NSMenuDelegate {
    private let backend = BackendController()
    private var window: NSWindow!
    private var webView: WKWebView!
    private var statusItem: NSStatusItem!
    private var statusMenu: NSMenu!
    private var refreshTimer: Timer?
    private var latestOverview: OverviewResponse?
    private var activeDownloads: [ObjectIdentifier: URL] = [:]
    private var dashboardRetries = 0

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.appearance = NSAppearance(named: .darkAqua)
        setupMainMenu()
        setupStatusBar()
        setupWindow()

        NSWorkspace.shared.notificationCenter.addObserver(
            self,
            selector: #selector(handleSystemWake),
            name: NSWorkspace.didWakeNotification,
            object: nil
        )

        loadLoadingPlaceholder("Запуск CodexManager...")

        backend.startIfNeeded(
            onStatus: { [weak self] msg in
                self?.loadLoadingPlaceholder(msg, isError: false)
            },
            completion: { [weak self] ok, errMsg in
                guard let self = self else { return }
                if ok {
                    self.loadDashboard()
                    self.fetchOverview()
                    self.startRefreshTimer()
                } else {
                    self.loadLoadingPlaceholder(errMsg ?? "Ошибка запуска бэкенда", isError: true)
                    self.updateStatusBarTitle("Ошибка", state: .offline, tooltip: errMsg ?? "Ошибка запуска CodexManager")
                }
            }
        )
    }

    func applicationWillTerminate(_ notification: Notification) {
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        refreshTimer?.invalidate()
        backend.stop()
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        notifyWebViewActivated()
        fetchOverview()
    }

    @objc private func handleSystemWake() {
        notifyWebViewActivated()
        fetchOverview()
    }

    private func notifyWebViewActivated() {
        triggerLiveQuotaRefresh(activeOnly: false, minAgeSec: 15)
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript(
                "window.dispatchEvent(new Event('codex-app-activated'));",
                completionHandler: nil
            )
        }
    }

    private func triggerLiveQuotaRefresh(activeOnly: Bool, minAgeSec: Int) {
        var comps = URLComponents(
            url: backend.baseURL.appendingPathComponent("api/accounts/refresh-quotas-now"),
            resolvingAgainstBaseURL: false
        )
        comps?.queryItems = [
            URLQueryItem(name: "min_age_sec", value: String(minAgeSec)),
            URLQueryItem(name: "active_only", value: activeOnly ? "true" : "false"),
        ]
        guard let url = comps?.url else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 3.0
        BackendController.directSession.dataTask(with: req) { [weak self] _, _, _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) {
                self?.fetchOverview()
            }
        }.resume()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    // MARK: - Window & WebView

    private func setupWindow() {
        let contentRect = NSRect(x: 0, y: 0, width: 1320, height: 840)
        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]
        window = NSWindow(contentRect: contentRect, styleMask: style, backing: .buffered, defer: false)
        window.title = "CodexManager"
        window.minSize = NSSize(width: 960, height: 640)
        window.backgroundColor = NSColor(red: 0.043, green: 0.047, blue: 0.059, alpha: 1.0)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()

        let config = WKWebViewConfiguration()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        webView = WKWebView(frame: window.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.setValue(false, forKey: "drawsBackground")

        window.contentView?.addSubview(webView)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        // Hide to Menu Bar instead of quitting
        sender.orderOut(nil)
        return false
    }

    @objc private func showMainWindow() {
        if !window.isVisible {
            window.makeKeyAndOrderFront(nil)
        } else {
            window.orderFront(nil)
        }
        NSApp.activate(ignoringOtherApps: true)
        notifyWebViewActivated()
        fetchOverview()
    }

    @objc private func reloadWebView() {
        loadDashboard()
        fetchOverview()
    }

    private func loadDashboard() {
        dashboardRetries = 0
        let req = URLRequest(url: backend.baseURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        webView.load(req)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        dashboardRetries = 0
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled {
            return
        }
        if dashboardRetries < 5 {
            dashboardRetries += 1
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                guard let self = self else { return }
                let req = URLRequest(url: self.backend.baseURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
                self.webView.load(req)
            }
        }
    }

    private func escapeHTML(_ text: String) -> String {
        return text
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
            .replacingOccurrences(of: "\"", with: "&quot;")
            .replacingOccurrences(of: "'", with: "&#39;")
    }

    private func loadLoadingPlaceholder(_ message: String, isError: Bool = false) {
        let accent = isError ? "#ef4444" : "#34d399"
        let safeMessage = escapeHTML(message)
        let html = """
        <!doctype html>
        <html lang="ru">
        <head><meta charset="utf-8"><style>
          body { margin:0; background:#0b0c0f; color:#e5e7eb; font-family:-apple-system,BlinkMacSystemFont,sans-serif;
                 display:flex; align-items:center; justify-content:center; height:100vh; }
          .card { background:#111318; border:1px solid rgba(255,255,255,0.08); border-radius:14px;
                  padding:28px 34px; max-width:440px; text-align:center; }
          .dot { width:10px; height:10px; border-radius:50%; background:\(accent); display:inline-block; margin-right:8px; }
          h1 { font-size:16px; font-weight:600; margin:0 0 10px 0; }
          p { font-size:13px; color:#9ca3af; margin:0; line-height:1.5; }
        </style></head>
        <body><div class="card">
          <h1><span class="dot"></span>CodexManager</h1>
          <p>\(safeMessage)</p>
        </div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "CodexManager"
        alert.informativeText = message
        alert.addButton(withTitle: "Подтвердить")
        alert.addButton(withTitle: "Отмена")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "CodexManager"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
        completionHandler()
    }

    // Native file picker for <input type="file"> (Import JSON backup)
    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.title = "Выберите JSON-бэкап CodexManager"
        panel.prompt = "Импортировать"
        let response = panel.runModal()
        completionHandler(response == .OK ? panel.urls : nil)
    }

    // Native download handling for Export JSON backup
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        preferences: WKWebpagePreferences,
        decisionHandler: @escaping (WKNavigationActionPolicy, WKWebpagePreferences) -> Void
    ) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download, preferences)
            return
        }
        decisionHandler(.allow, preferences)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if let http = navigationResponse.response as? HTTPURLResponse,
           let disp = http.value(forHTTPHeaderField: "Content-Disposition"),
           disp.lowercased().contains("attachment") {
            decisionHandler(.download)
            return
        }
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        DispatchQueue.main.async {
            let panel = NSSavePanel()
            panel.title = "Сохранить бэкап CodexManager"
            panel.prompt = "Сохранить"
            panel.nameFieldStringValue = suggestedFilename.isEmpty ? "codex-mgr-backup.json" : suggestedFilename
            panel.canCreateDirectories = true
            if let desktop = FileManager.default.urls(for: .desktopDirectory, in: .userDomainMask).first {
                panel.directoryURL = desktop
            }
            if panel.runModal() == .OK, let dest = panel.url {
                try? FileManager.default.removeItem(at: dest)
                self.activeDownloads[ObjectIdentifier(download)] = dest
                completionHandler(dest)
            } else {
                completionHandler(nil)
            }
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        let key = ObjectIdentifier(download)
        if let dest = activeDownloads.removeValue(forKey: key) {
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dest.path)
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        activeDownloads.removeValue(forKey: ObjectIdentifier(download))
    }

    // MARK: - Main macOS Menu (enables Cmd+C/V/X/A/W/R/Q inside WKWebView)

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        // App menu
        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "CodexManager")
        appMenu.addItem(withTitle: "Открыть CodexManager", action: #selector(showMainWindow), keyEquivalent: "o")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "Скрыть CodexManager", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "Выйти из CodexManager", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // Edit menu
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Правка")
        editMenu.addItem(withTitle: "Отменить", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Повторить", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Вырезать", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Копировать", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Вставить", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Выделить всё", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // View menu
        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "Вид")
        viewMenu.addItem(withTitle: "Обновить", action: #selector(reloadWebView), keyEquivalent: "r")
        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        // Window menu
        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "Окно")
        winMenu.addItem(withTitle: "Скрыть в Menu Bar", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winMenu.addItem(withTitle: "Свернуть", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winItem.submenu = winMenu
        mainMenu.addItem(winItem)

        NSApp.mainMenu = mainMenu
    }

    // MARK: - Menu Bar (NSStatusBar)

    private enum RouterIndicator {
        case online
        case warning
        case offline
    }

    private func makeStatusDotImage(_ state: RouterIndicator) -> NSImage {
        let size = NSSize(width: 9, height: 9)
        let img = NSImage(size: size, flipped: false) { rect in
            let color: NSColor
            switch state {
            case .online:
                color = NSColor(red: 0.133, green: 0.773, blue: 0.545, alpha: 1.0) // #22c58b
            case .warning:
                color = NSColor(red: 0.941, green: 0.706, blue: 0.329, alpha: 1.0) // #f0b454
            case .offline:
                color = NSColor(red: 0.937, green: 0.267, blue: 0.267, alpha: 1.0) // #ef4444
            }
            color.setFill()
            NSBezierPath(ovalIn: rect.insetBy(dx: 0.75, dy: 0.75)).fill()
            return true
        }
        img.isTemplate = false
        return img
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusBarTitle("Codex...", state: .warning, tooltip: "CodexManager — запуск...")

        statusMenu = NSMenu()
        statusMenu.delegate = self
        statusItem.menu = statusMenu
        rebuildStatusMenu()
    }

    private func updateStatusBarTitle(_ title: String, state: RouterIndicator = .offline, tooltip: String? = nil) {
        if let btn = statusItem.button {
            btn.image = makeStatusDotImage(state)
            btn.imagePosition = .imageLeading
            btn.title = " \(title)"
            btn.font = NSFont.monospacedDigitSystemFont(ofSize: 12.5, weight: .medium)
            if let tip = tooltip {
                btn.toolTip = tip
            }
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        triggerLiveQuotaRefresh(activeOnly: false, minAgeSec: 20)
        fetchOverview()
    }

    private func startRefreshTimer() {
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 15.0, repeats: true) { [weak self] _ in
            self?.fetchOverview()
        }
    }

    private func formatPct(_ val: Double?) -> String {
        guard let v = val else { return "–" }
        return "\(Int(round(v)))%"
    }

    private func fetchOverview() {
        let url = backend.baseURL.appendingPathComponent("api/overview")
        var req = URLRequest(url: url)
        req.timeoutInterval = 4.0
        BackendController.directSession.dataTask(with: req) { [weak self] data, resp, _ in
            guard let self = self else { return }
            guard let http = resp as? HTTPURLResponse,
                  http.statusCode == 200,
                  let data = data,
                  let decoded = try? JSONDecoder().decode(OverviewResponse.self, from: data) else {
                DispatchQueue.main.async {
                    self.updateStatusBarTitle(
                        "API OFF",
                        state: .offline,
                        tooltip: "CodexManager — нет связи с локальным API \(self.backend.baseURL.absoluteString)"
                    )
                }
                return
            }
            DispatchQueue.main.async {
                self.latestOverview = decoded
                self.updateHeaderFromOverview(decoded)
                self.rebuildStatusMenu()
            }
        }.resume()
    }

    private func updateHeaderFromOverview(_ ov: OverviewResponse) {
        let routerRunning = ov.router?.running == true
        let routerFailClosed = ov.router?.fail_closed != false
        let portStr = ov.router.map { "\($0.host):\($0.port)" } ?? "–"

        if let active = ov.active_alias,
           let acc = ov.accounts.first(where: { $0.alias == active }) {
            let q5 = formatPct(acc.quota_5h_used_pct)
            let qw = formatPct(acc.quota_weekly_used_pct)
            let flag = acc.proxy_info?.country_flag ?? ""
            if routerRunning && !routerFailClosed {
                updateStatusBarTitle(
                    "\(active) · \(q5)/\(qw)",
                    state: .online,
                    tooltip: "CodexManager · \(active) \(flag) · Роутер \(portStr) Онлайн"
                )
            } else {
                updateStatusBarTitle(
                    "\(active) · OFF",
                    state: .warning,
                    tooltip: "CodexManager · \(active) · Роутер \(portStr) не активен"
                )
            }
        } else {
            updateStatusBarTitle(
                "Fail-closed",
                state: .offline,
                tooltip: "CodexManager · Аккаунт не выбран · Роутер \(portStr) Fail-closed"
            )
        }
    }

    private func rebuildStatusMenu() {
        statusMenu.removeAllItems()

        if let ov = latestOverview {
            let routerLine: String
            if let r = ov.router, r.running {
                if r.fail_closed == true {
                    routerLine = "Роутер: \(r.host):\(r.port) · Fail-closed"
                } else {
                    routerLine = "Роутер: \(r.host):\(r.port) · \(r.active_alias ?? "–")"
                }
            } else {
                routerLine = "Роутер: остановлен"
            }
            let header = NSMenuItem(title: routerLine, action: nil, keyEquivalent: "")
            header.isEnabled = false
            statusMenu.addItem(header)
            statusMenu.addItem(NSMenuItem.separator())

            if ov.accounts.isEmpty {
                let empty = NSMenuItem(title: "Нет аккаунтов", action: nil, keyEquivalent: "")
                empty.isEnabled = false
                statusMenu.addItem(empty)
            } else {
                for acc in ov.accounts {
                    let dot: String
                    if acc.status == "deactivated" || acc.status == "jailed_403" || acc.status == "session_expired" {
                        dot = "🔴"
                    } else if acc.in_cooldown == true || acc.status == "cooldown" || acc.status == "new" || acc.status == "logged_in" {
                        dot = "🟡"
                    } else {
                        dot = "🟢"
                    }
                    let flag = acc.proxy_info?.country_flag ?? "🌐"
                    let q5 = formatPct(acc.quota_5h_used_pct)
                    let qw = formatPct(acc.quota_weekly_used_pct)
                    let title = "\(dot) \(acc.alias)  \(flag)  \(q5)/\(qw)"
                    let item = NSMenuItem(title: title, action: #selector(switchAccountFromMenu(_:)), keyEquivalent: "")
                    item.target = self
                    item.representedObject = acc.alias
                    if acc.is_active == true {
                        item.state = .on
                    }
                    if acc.status == "deactivated" {
                        item.isEnabled = false
                    }
                    statusMenu.addItem(item)
                }
            }
        } else {
            let loading = NSMenuItem(title: "Подключение к API...", action: nil, keyEquivalent: "")
            loading.isEnabled = false
            statusMenu.addItem(loading)
        }

        statusMenu.addItem(NSMenuItem.separator())

        let openItem = NSMenuItem(title: "Открыть CodexManager", action: #selector(showMainWindow), keyEquivalent: "")
        openItem.target = self
        statusMenu.addItem(openItem)

        let refreshItem = NSMenuItem(title: "Обновить статус", action: #selector(refreshFromMenu), keyEquivalent: "")
        refreshItem.target = self
        statusMenu.addItem(refreshItem)

        statusMenu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(title: "Выйти из CodexManager", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        statusMenu.addItem(quitItem)
    }

    @objc private func refreshFromMenu() {
        fetchOverview()
        webView.reload()
    }

    @objc private func switchAccountFromMenu(_ sender: NSMenuItem) {
        guard let alias = sender.representedObject as? String else { return }
        performSwitch(alias: alias, force: false)
    }

    private func performSwitch(alias: String, force: Bool) {
        var allowed = CharacterSet.urlPathAllowed
        allowed.remove("/")
        let encodedAlias = alias.addingPercentEncoding(withAllowedCharacters: allowed) ?? alias
        guard var comps = URLComponents(url: backend.baseURL, resolvingAgainstBaseURL: false) else { return }
        comps.percentEncodedPath = "/api/accounts/\(encodedAlias)/switch"
        guard let url = comps.url else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["force": force, "restart_codex": false])
        req.timeoutInterval = 10.0

        BackendController.directSession.dataTask(with: req) { [weak self] data, _, _ in
            guard let self = self,
                  let data = data,
                  let res = try? JSONDecoder().decode(SwitchResponse.self, from: data) else {
                return
            }
            DispatchQueue.main.async {
                if res.ok {
                    self.fetchOverview()
                } else if res.status == "needs_confirm" {
                    NSApp.activate(ignoringOtherApps: true)
                    let alert = NSAlert()
                    alert.alertStyle = .warning
                    alert.messageText = "Переключить на \(alias)?"
                    alert.informativeText = res.message ?? "Аккаунт находится в отлёжке или jailed_403."
                    alert.addButton(withTitle: "Переключить всё равно")
                    alert.addButton(withTitle: "Отмена")
                    if alert.runModal() == .alertFirstButtonReturn {
                        self.performSwitch(alias: alias, force: true)
                    }
                } else {
                    NSApp.activate(ignoringOtherApps: true)
                    let alert = NSAlert()
                    alert.alertStyle = .informational
                    alert.messageText = "Не удалось переключить на \(alias)"
                    alert.informativeText = res.message ?? res.status
                    alert.addButton(withTitle: "OK")
                    alert.runModal()
                }
            }
        }.resume()
    }
}

// MARK: - Entry Point

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
