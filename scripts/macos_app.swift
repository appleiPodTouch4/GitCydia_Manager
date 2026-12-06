import Cocoa
import Security
import WebKit

private func generateSecretHex(bytes count: Int = 32) -> String {
    var bytes = [UInt8](repeating: 0, count: count)
    let status = SecRandomCopyBytes(kSecRandomDefault, count, &bytes)
    if status != errSecSuccess {
        return UUID().uuidString.replacingOccurrences(of: "-", with: "")
            + UUID().uuidString.replacingOccurrences(of: "-", with: "")
    }
    return bytes.map { String(format: "%02x", $0) }.joined()
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var loadingOverlay: NSView!
    private var loadingLabel: NSTextField!
    private var loadingSpinner: NSProgressIndicator!

    private var serverProcess: Process?
    private var serverURL: URL?
    private var serverOutputTail = ""
    private var stoppingServer = false

    private let appSecret = generateSecretHex()
    private var repoDir: URL?
    private var pageLoaded = false
    private var pendingDropURLs: [URL] = []
    private var allowClose = false
    private var allowTerminate = false

    private static let repoPathDefaultsKey = "GitCydiaRepoPath"

    // MARK: - 生命周期

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenu()
        setupWindow()
        NSApp.activate(ignoringOtherApps: true)

        if let dir = resolveRepoDir() {
            repoDir = dir
            startServer(in: dir)
        } else if let picked = promptForRepoDir() {
            repoDir = picked
            UserDefaults.standard.set(picked.path, forKey: Self.repoPathDefaultsKey)
            startServer(in: picked)
        } else {
            allowTerminate = true
            NSApp.terminate(nil)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window?.makeKeyAndOrderFront(nil)
        }
        NSApp.activate(ignoringOtherApps: true)
        return true
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        let debs = urls.filter { $0.isFileURL && $0.pathExtension.lowercased() == "deb" }
        guard !debs.isEmpty else { return }
        pendingDropURLs.append(contentsOf: debs)
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        flushPendingDrops()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if allowTerminate || allowClose || !pageLoaded {
            return .terminateNow
        }
        confirmDiscardUnsaved { [weak self] shouldClose in
            guard let self = self else { return }
            if shouldClose {
                self.allowTerminate = true
            }
            NSApp.reply(toApplicationShouldTerminate: shouldClose)
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopServer()
    }

    // MARK: - 窗口与菜单

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1160, height: 760)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "GitCydia Manager"
        window.minSize = NSSize(width: 820, height: 560)
        window.center()
        window.setFrameAutosaveName("GitCydiaManagerMainWindow")
        window.delegate = self

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")

        webView = WKWebView(frame: window.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.uiDelegate = self
        webView.navigationDelegate = self
        webView.setValue(false, forKey: "drawsBackground")

        let container = NSView(frame: window.contentView!.bounds)
        container.autoresizingMask = [.width, .height]
        container.addSubview(webView)

        loadingOverlay = NSView(frame: container.bounds)
        loadingOverlay.autoresizingMask = [.width, .height]
        loadingOverlay.wantsLayer = true
        loadingOverlay.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false

        loadingSpinner = NSProgressIndicator()
        loadingSpinner.style = .spinning
        loadingSpinner.controlSize = .regular
        loadingSpinner.startAnimation(nil)

        loadingLabel = NSTextField(labelWithString: "正在启动 GitCydia Manager…")
        loadingLabel.font = NSFont.systemFont(ofSize: 13)
        loadingLabel.textColor = .secondaryLabelColor

        stack.addArrangedSubview(loadingSpinner)
        stack.addArrangedSubview(loadingLabel)
        loadingOverlay.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: loadingOverlay.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: loadingOverlay.centerYAnchor)
        ])

        container.addSubview(loadingOverlay)
        window.contentView = container
        window.makeKeyAndOrderFront(nil)
    }

    private func setupMenu() {
        let mainMenu = NSMenu()

        // 应用菜单
        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 GitCydia Manager", action: #selector(showAbout), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 GitCydia Manager", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "显示全部", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 GitCydia Manager", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        // 文件菜单
        let fileMenuItem = NSMenuItem()
        let fileMenu = NSMenu(title: "文件")
        fileMenu.addItem(withTitle: "选择 .deb 上传…", action: #selector(pickDebToUpload), keyEquivalent: "u")
        fileMenu.addItem(.separator())
        fileMenu.addItem(withTitle: "在访达中打开仓库目录", action: #selector(openRepoInFinder), keyEquivalent: "o")
        fileMenu.addItem(withTitle: "切换仓库目录…", action: #selector(switchRepoDir), keyEquivalent: "")
        fileMenu.addItem(.separator())
        fileMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        fileMenuItem.submenu = fileMenu
        mainMenu.addItem(fileMenuItem)

        // 编辑菜单（确保 WKWebView 输入框支持复制粘贴与全选）
        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        // 显示菜单
        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: "显示")
        viewMenu.addItem(withTitle: "重新加载面板", action: #selector(reloadPage), keyEquivalent: "r")
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        // 窗口菜单
        let windowMenuItem = NSMenuItem()
        let windowMenu = NSMenu(title: "窗口")
        windowMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "缩放", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        windowMenuItem.submenu = windowMenu
        mainMenu.addItem(windowMenuItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    // MARK: - 仓库路径解析

    private func isValidRepoDir(_ dir: URL) -> Bool {
        let fm = FileManager.default
        return fm.fileExists(atPath: dir.appendingPathComponent("manager.html").path)
            && fm.fileExists(atPath: dir.appendingPathComponent("scripts/manager_server.py").path)
    }

    private func resolveRepoDir() -> URL? {
        let sibling = Bundle.main.bundleURL.deletingLastPathComponent()
        if isValidRepoDir(sibling) { return sibling }

        if let saved = UserDefaults.standard.string(forKey: Self.repoPathDefaultsKey) {
            let u = URL(fileURLWithPath: saved)
            if isValidRepoDir(u) { return u }
        }

        if let bundled = Bundle.main.object(forInfoDictionaryKey: "GitCydiaRepoPath") as? String, !bundled.isEmpty {
            let u = URL(fileURLWithPath: bundled)
            if isValidRepoDir(u) { return u }
        }

        return nil
    }

    private func promptForRepoDir() -> URL? {
        let panel = NSOpenPanel()
        panel.message = "请选择包含 manager.html 的 GitCydia_Manager 项目文件夹"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let dir = panel.url else { return nil }
        if isValidRepoDir(dir) { return dir }

        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "目录无效"
        alert.informativeText = "所选目录缺少 manager.html 或 scripts/manager_server.py。"
        alert.runModal()
        return nil
    }

    // MARK: - 本地服务管理

    private func findPython3() -> URL? {
        let candidates = [
            "/usr/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3"
        ]
        let fm = FileManager.default
        for path in candidates where fm.isExecutableFile(atPath: path) {
            return URL(fileURLWithPath: path)
        }
        return nil
    }

    private func startServer(in dir: URL) {
        stopServer()
        pageLoaded = false
        serverURL = nil
        serverOutputTail = ""
        stoppingServer = false
        showLoading("正在启动本地服务并读取 Token…")

        guard let pythonURL = findPython3() else {
            showFatalError("找不到 python3", detail: "请先安装 Xcode Command Line Tools 或 python3。")
            return
        }

        let proc = Process()
        proc.executableURL = pythonURL
        proc.arguments = [
            "-u",
            dir.appendingPathComponent("scripts/manager_server.py").path,
            "--no-open"
        ]
        proc.currentDirectoryURL = dir

        // 从访达/程序坞启动的 .app 默认 PATH 极精简，补全常见用户路径以便找到 gh 等工具
        var env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        let extraPaths = [
            "\(home)/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin"
        ]
        let oldPath = env["PATH"] ?? ""
        env["PATH"] = (extraPaths + (oldPath.isEmpty ? [] : [oldPath])).joined(separator: ":")
        env["GITCYDIA_APP_SECRET"] = appSecret
        env["PYTHONUTF8"] = "1"
        proc.environment = env

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe

        var lineBuffer = ""
        let bufferLock = NSLock()

        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else {
                handle.readabilityHandler = nil
                return
            }
            guard let self = self else { return }

            bufferLock.lock()
            lineBuffer += text
            let parts = lineBuffer.components(separatedBy: "\n")
            lineBuffer = parts.last ?? ""
            let completed = parts.dropLast()
            bufferLock.unlock()

            for rawLine in completed {
                let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                if line.hasPrefix("READY ") {
                    let urlStr = String(line.dropFirst("READY ".count)).trimmingCharacters(in: .whitespaces)
                    if let url = URL(string: urlStr) {
                        DispatchQueue.main.async {
                            self.onServerReady(url)
                        }
                    }
                } else if !line.isEmpty {
                    DispatchQueue.main.async {
                        self.serverOutputTail = (self.serverOutputTail + "\n" + line).suffix(600).description
                    }
                }
            }
        }

        proc.terminationHandler = { [weak self] finished in
            pipe.fileHandleForReading.readabilityHandler = nil
            DispatchQueue.main.async {
                guard let self = self, !self.stoppingServer else { return }
                if self.serverURL == nil {
                    let detail = self.serverOutputTail.trimmingCharacters(in: .whitespacesAndNewlines)
                    self.showFatalError(
                        "本地服务启动失败（退出码 \(finished.terminationStatus)）",
                        detail: detail.isEmpty ? "请检查 scripts/manager_server.py 是否可正常运行。" : detail
                    )
                }
            }
        }

        do {
            try proc.run()
            serverProcess = proc
        } catch {
            showFatalError("无法启动 python3", detail: error.localizedDescription)
        }
    }

    private func onServerReady(_ url: URL) {
        guard serverURL == nil else { return }
        serverURL = url
        var comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
        comps?.queryItems = [URLQueryItem(name: "page", value: "packages")]
        let target = comps?.url ?? url
        webView.load(URLRequest(url: target))
    }

    private func stopServer() {
        stoppingServer = true
        guard let proc = serverProcess else { return }
        serverProcess = nil
        if proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(0.6)
            while proc.isRunning && Date() < deadline {
                usleep(20_000)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
    }

    // MARK: - 拖放 .deb 到 App 图标

    private func flushPendingDrops() {
        guard pageLoaded, let base = serverURL, !pendingDropURLs.isEmpty else { return }
        let urls = pendingDropURLs
        pendingDropURLs.removeAll()

        let stageURL = base.appendingPathComponent("api/stage-files")
        var req = URLRequest(url: stageURL)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(appSecret, forHTTPHeaderField: "X-App-Secret")

        let payload: [String: Any] = ["paths": urls.map { $0.path }]
        guard let body = try? JSONSerialization.data(withJSONObject: payload) else { return }
        req.httpBody = body

        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            guard
                let self = self,
                let data = data,
                let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                let items = obj["items"] as? [[String: Any]],
                !items.isEmpty,
                let itemsData = try? JSONSerialization.data(withJSONObject: items),
                let itemsJSON = String(data: itemsData, encoding: .utf8)
            else { return }

            DispatchQueue.main.async {
                self.webView.evaluateJavaScript("window.__gitcydiaImportStaged && window.__gitcydiaImportStaged(\(itemsJSON))")
            }
        }.resume()
    }

    // MARK: - 菜单动作

    @objc private func pickDebToUpload() {
        webView?.evaluateJavaScript("window.__gitcydiaPickDeb && window.__gitcydiaPickDeb()")
    }

    @objc private func reloadPage() {
        webView?.reload()
    }

    @objc private func openRepoInFinder() {
        if let dir = repoDir {
            NSWorkspace.shared.open(dir)
        }
    }

    @objc private func switchRepoDir() {
        guard let picked = promptForRepoDir() else { return }
        repoDir = picked
        UserDefaults.standard.set(picked.path, forKey: Self.repoPathDefaultsKey)
        startServer(in: picked)
    }

    @objc private func showAbout() {
        let alert = NSAlert()
        alert.messageText = "GitCydia Manager"
        alert.informativeText = "原生 macOS 桌面客户端\n仓库目录：\(repoDir?.path ?? "未设置")\n\n可将 .deb 文件直接拖入窗口任意位置或拖到程序坞图标上传。"
        alert.runModal()
    }

    // MARK: - 关闭确认

    private func confirmDiscardUnsaved(_ completion: @escaping (Bool) -> Void) {
        webView.evaluateJavaScript("Boolean(window.__gitcydiaHasUnsaved && window.__gitcydiaHasUnsaved())") { [weak self] result, _ in
            let hasUnsaved = (result as? Bool) ?? false
            guard hasUnsaved else {
                completion(true)
                return
            }
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "存在未提交的分类更改"
            alert.informativeText = "现在退出会丢失暂存的移动或分类改动，确定要关闭吗？"
            alert.addButton(withTitle: "取消")
            alert.addButton(withTitle: "放弃更改并退出")
            if let win = self?.window {
                alert.beginSheetModal(for: win) { resp in
                    completion(resp == .alertSecondButtonReturn)
                }
            } else {
                completion(alert.runModal() == .alertSecondButtonReturn)
            }
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if allowClose || !pageLoaded {
            return true
        }
        confirmDiscardUnsaved { [weak self] shouldClose in
            guard let self = self, shouldClose else { return }
            self.allowClose = true
            sender.close()
        }
        return false
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView.url?.host == "127.0.0.1" {
            hideLoading()
            pageLoaded = true
            flushPendingDrops()
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled { return }
        showLoading("页面加载失败：\(error.localizedDescription)")
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        // 允许描述页预览 iframe (about:srcdoc) 等子帧
        if let frame = navigationAction.targetFrame, !frame.isMainFrame {
            decisionHandler(.allow)
            return
        }

        guard let url = navigationAction.request.url else {
            decisionHandler(.cancel)
            return
        }

        let scheme = (url.scheme ?? "").lowercased()
        let isLocalMain = (scheme == "http" && url.host == "127.0.0.1" && url.port == serverURL?.port)

        if navigationAction.targetFrame == nil {
            if scheme == "http" || scheme == "https" {
                NSWorkspace.shared.open(url)
            }
            decisionHandler(.cancel)
            return
        }

        if isLocalMain || url.absoluteString == "about:blank" {
            decisionHandler(.allow)
            return
        }

        if scheme == "http" || scheme == "https" {
            NSWorkspace.shared.open(url)
        }
        decisionHandler(.cancel)
    }

    // MARK: - WKUIDelegate

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = navigationAction.request.url {
            let scheme = (url.scheme ?? "").lowercased()
            if scheme == "http" || scheme == "https" {
                NSWorkspace.shared.open(url)
            }
        }
        return nil
    }

    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        panel.beginSheetModal(for: window) { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "提示"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.runModal()
        completionHandler()
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "确认操作"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "请输入"
        alert.informativeText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")

        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        alert.window.initialFirstResponder = input

        if alert.runModal() == .alertFirstButtonReturn {
            completionHandler(input.stringValue)
        } else {
            completionHandler(nil)
        }
    }

    // MARK: - 加载状态与报错

    private func showLoading(_ text: String) {
        loadingLabel.stringValue = text
        loadingSpinner.startAnimation(nil)
        loadingOverlay.isHidden = false
    }

    private func hideLoading() {
        loadingSpinner.stopAnimation(nil)
        loadingOverlay.isHidden = true
    }

    private func showFatalError(_ title: String, detail: String) {
        hideLoading()
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = title
        alert.informativeText = detail
        alert.runModal()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
