import AppKit
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications

@propertyWrapper
struct LocalState<Value>: DynamicProperty {
    private var storage: SwiftUI.State<Value>
    init(wrappedValue: Value) { storage = SwiftUI.State(wrappedValue: wrappedValue) }
    var wrappedValue: Value {
        get { storage.wrappedValue }
        nonmutating set { storage.wrappedValue = newValue }
    }
    var projectedValue: Binding<Value> { storage.projectedValue }
}

typealias Record = [String: Any]

func records(_ value: Any?) -> [Record] { value as? [Record] ?? [] }
func record(_ value: Any?) -> Record { value as? Record ?? [:] }
func word(_ value: Any?, fallback: String = "—") -> String {
    if let text = value as? String, !text.isEmpty { return text }
    if let number = value as? NSNumber { return number.stringValue }
    return fallback
}
func jsonData(_ value: Any?) -> Data? {
    guard let text = value as? String else { return nil }
    return text.data(using: .utf8)
}
func parsedRecord(_ value: Any?) -> Record {
    guard let data = jsonData(value) else { return [:] }
    return record(try? JSONSerialization.jsonObject(with: data))
}
func pretty(_ value: Any?) -> String {
    if let string = value as? String { return string }
    guard let value else { return "∅" }
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.fragmentsAllowed, .sortedKeys]),
       let text = String(data: data, encoding: .utf8) { return text }
    return String(describing: value)
}
func timestamp(_ value: Any?) -> String {
    let raw = word(value)
    let iso = ISO8601DateFormatter()
    iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let parsed = iso.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
    guard let parsed else { return raw }
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(identifier: "America/Los_Angeles")
    formatter.dateFormat = "MMM d, yyyy  HH:mm:ss z"
    return formatter.string(from: parsed)
}

enum Page: String, CaseIterable, Identifiable {
    case overview = "Overview"
    case timeline = "Timeline"
    case explorer = "JSON Explorer"
    case analysis = "AI Analysis"
    case settings = "Settings"
    var id: String { rawValue }
    var icon: String {
        switch self {
        case .overview: "rectangle.grid.2x2"
        case .timeline: "clock"
        case .explorer: "chevron.left.forwardslash.chevron.right"
        case .analysis: "text.magnifyingglass"
        case .settings: "gearshape"
        }
    }
}

enum UpdateMode {
    case manual, email, official

    init(_ configuration: Record) {
        if configuration["official"] is Record { self = .official }
        else if configuration["gmail"] is Record { self = .email }
        else { self = .manual }
    }

    var label: String {
        switch self {
        case .manual: "手动更新"
        case .email: "邮件提醒"
        case .official: "USCIS API"
        }
    }
}

let publicStatusURL = URL(string: "https://egov.uscis.gov/")!
let overviewURL = "uscis-tracker://overview"

struct BridgeResult: Sendable {
    let stdout: Data
    let stderr: String
    let code: Int32
}

var previewDataPath: String? {
    let arguments = ProcessInfo.processInfo.arguments
    guard let index = arguments.firstIndex(of: "--preview-data"),
          arguments.indices.contains(index + 1) else { return nil }
    return arguments[index + 1]
}

func bridge(_ args: [String], setup: Bool = false, input: Data? = nil) -> BridgeResult {
    let executable = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
        .first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
    let process = Process()
    process.executableURL = URL(fileURLWithPath: executable)
    let resource = Bundle.main.resourceURL ?? URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    let stagedData = previewDataPath.map { ["--data-dir", $0] } ?? []
    process.arguments = [resource.appendingPathComponent(setup ? "setup_tracker.py" : "tracker.py").path] + stagedData + args
    var environment = ProcessInfo.processInfo.environment
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    process.environment = environment
    let output = Pipe()
    let error = Pipe()
    process.standardOutput = output
    process.standardError = error
    let pipe = input == nil ? nil : Pipe()
    if let pipe { process.standardInput = pipe }
    do {
        try process.run()
        if let pipe, let input {
            try pipe.fileHandleForWriting.write(contentsOf: input)
            try pipe.fileHandleForWriting.close()
        }
        let bytes = output.fileHandleForReading.readDataToEndOfFile()
        let err = error.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return BridgeResult(stdout: bytes, stderr: String(decoding: err, as: UTF8.self), code: process.terminationStatus)
    } catch {
        return BridgeResult(stdout: Data(), stderr: error.localizedDescription, code: 1)
    }
}

@MainActor
final class Model: ObservableObject {
    @Published var page: Page? = .overview
    @Published var overview: Record = [:]
    @Published var timeline: Record = [:]
    @Published var snapshots: [Record] = []
    @Published var reports: [Record] = []
    @Published var settings: Record = [:]
    @Published var installed: Record = [:]
    @Published var pending = false
    @Published var analyzing = false
    @Published var modelRuntime: Record = [:]
    @Published var error = ""
    @Published var toast = ""
    @Published var importKind: String?
    private var refreshing = false
    private var refreshAgain = false

    func invoke(_ args: [String], setup: Bool = false, input: Data? = nil) async -> Record? {
        let result = await Task.detached(priority: .utility) { bridge(args, setup: setup, input: input) }.value
        if result.code != 0 {
            let message = parsedRecord(result.stderr)["error"] as? String
            error = message ?? result.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
            return nil
        }
        return record(try? JSONSerialization.jsonObject(with: result.stdout))
    }

    func start() async {
        if previewDataPath == nil { _ = await invoke(["prepare"], setup: true) }
        if error.isEmpty { await refresh() }
    }

    func refresh(reloadIfBusy: Bool = false) async {
        if refreshing {
            if reloadIfBusy { refreshAgain = true }
            return
        }
        refreshing = true
        defer { refreshing = false }
        repeat {
            refreshAgain = false
            if let data = await invoke(["view", "overview"]) { overview = data }
            if let data = await invoke(["view", "timeline"]) { timeline = data }
            if let data = await invoke(["view", "snapshots"]) { snapshots = records(data["items"]) }
            if let data = await invoke(["view", "reports"]) { reports = records(data["items"]) }
            if let data = await invoke(["view", "settings"]) { settings = data }
            readModelRuntime()
            if let data = await invoke(["status"], setup: true) { installed = data }
        } while refreshAgain
    }

    func action(_ args: [String], setup: Bool = false) {
        guard !pending else { return }
        if previewDataPath != nil { error = "预览仅可查看。请从 Applications 启动以更改设置。"; return }
        pending = true
        error = ""
        Task {
            if let response = await invoke(args, setup: setup) {
                if args.first == "retry-auth" { _ = await invoke(["run"]) }
                toast = word(response["status"], fallback: "已完成 · 请查看本地结果")
                await refresh()
            }
            pending = false
        }
    }

    func addCase(_ receipt: String) async -> Bool {
        let normalized = receipt.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
        guard !pending, previewDataPath == nil,
              let data = try? JSONSerialization.data(withJSONObject: ["receipt": normalized]) else { return false }
        pending = true
        defer { pending = false }
        error = ""
        guard let answer = await invoke(["add-case"], setup: true, input: data) else { return false }
        toast = word(answer["status"])
        if let data = await invoke(["view", "overview"]) { overview = data }
        return true
    }

    func analyze(_ run: Int) {
        guard !analyzing, previewDataPath == nil else { return }
        analyzing = true
        Task {
            if let result = await invoke(["analyze", String(run)]) {
                toast = word(result["detail"], fallback: word(result["status"]))
                if let data = await invoke(["view", "reports"]) { reports = records(data["items"]) }
                readModelRuntime()
            }
            analyzing = false
        }
    }

    func readModelRuntime() {
        let root = previewDataPath.map { URL(fileURLWithPath: $0) } ??
            FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/USCIS Tracker")
        let file = root.appendingPathComponent("ai-runtime.json")
        if let data = try? Data(contentsOf: file),
           let modified = try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate,
           Date().timeIntervalSince(modified) < 18 {
            modelRuntime = record(try? JSONSerialization.jsonObject(with: data))
        } else if !modelRuntime.isEmpty { modelRuntime = [:] }
    }

    var modelInfo: Record { record(record(settings["ai"])["model_info"]) }
    var modelState: String {
        if analyzing { return "正在准备本机模型" }
        if modelInfo.isEmpty { return "正在检查本机模型" }
        if modelInfo["can_use_mlx"] as? Bool == false { return "Python 规则可用 · 本机不支持 Qwen MLX" }
        return modelInfo["installed"] as? Bool == true ? "本地模型待命" : "本地模型未下载"
    }
    var aiEnabled: Bool { record(installed["com.chuxuanfu.uscis-tracker.ai"])["registered"] as? Bool ?? false }

    func importFiles(_ urls: [URL], kind: String) {
        guard !urls.isEmpty else { return }
        if kind == "config" { action(["prepare", "--cases", urls[0].path], setup: true) }
        else if kind == "mail" { action(["mail-import"] + urls.map(\.path)) }
        else if kind == "knowledge" { action(["knowledge-add", urls[0].path]) }
        else { action(["import", "--source", kind] + urls.map(\.path)) }
    }

    var paused: Bool { overview["paused"] as? Bool ?? false }
    var workerEnabled: Bool { record(installed["com.chuxuanfu.uscis-tracker.worker"])["registered"] as? Bool ?? false }
    var cases: [Record] { records(overview["cases"]) }
    var updateMode: UpdateMode { UpdateMode(record(settings["settings"])) }
    var canQuery: Bool { !cases.isEmpty && updateMode != .manual }
    var backgroundStatus: String {
        if updateMode == .manual { return updateMode.label }
        if !workerEnabled { return "后台服务未启用" }
        if paused { return "后台已暂停" }
        return updateMode == .official ? "已安排自动查询" : "已安排邮件检查"
    }
}

@main
struct USCISApp: App {
    @StateObject private var model = Model()
    @Environment(\.openWindow) private var openWindow

    init() {
        let args = ProcessInfo.processInfo.arguments
        if args.count == 3 && args[1] == "--chatgpt-native-security" {
            chatGPTSecurity(args[2])
        }
        if args.count == 4 && args[1] == "--notify" {
            let notification = UNMutableNotificationContent()
            notification.title = args[2]
            notification.body = args[3]
            notification.sound = .default
            let limit = Date().addingTimeInterval(5)
            UNUserNotificationCenter.current().getNotificationSettings { settings in
                guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else { exit(2) }
                UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString,
                                                                             content: notification, trigger: nil)) { error in
                    exit(error == nil ? 0 : 1)
                }
            }
            while Date() < limit { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
            exit(1)
        }
        if args.contains("--self-test") {
            let left: Record = ["data": ["jurisdiction": "NBC", "events": [["eventCode": "FTA0"], ["eventCode": "IAF"]]]]
            let right: Record = ["data": ["jurisdiction": "NSC", "events": [["eventCode": "IAF"], ["eventCode": "FTA0"]], "actionRequired": true]]
            let tree = jsonTree("root", path: [], before: left, after: right)
            guard tree.children.first?.mark == .changed else { exit(11) }
            let children = tree.children.first?.children ?? []
            guard children.first(where: { $0.key == "jurisdiction" })?.mark == .changed else { exit(12) }
            guard children.first(where: { $0.key == "events" })?.mark == .same else { exit(13) }
            guard children.first(where: { $0.key == "actionRequired" })?.mark == .added else { exit(14) }
            guard tree.filtered("jurisd")?.children.count == 1 else { exit(15) }
            guard UpdateMode(["official": NSNull(), "gmail": NSNull()]) == .manual,
                  UpdateMode(["gmail": ["label": "test"]]) == .email,
                  UpdateMode(["official": ["client_id": "test"], "gmail": ["label": "test"]]) == .official else { exit(16) }
            print("Native JSON tree and comparison self-test passed")
            print("Native data source guidance self-test passed")
            exit(0)
        }
    }

    var body: some Scene {
        WindowGroup("USCIS Tracker", id: "main") {
            AppWindow(model: model)
                .frame(minWidth: 820, minHeight: 560)
                .handlesExternalEvents(preferring: [overviewURL], allowing: [overviewURL])
                .onOpenURL { url in
                    guard url.absoluteString == overviewURL else { return }
                    model.page = .overview
                    Task { await model.refresh(reloadIfBusy: true) }
                }
                .task {
                    await model.start()
                    while !Task.isCancelled {
                        do { try await Task.sleep(for: .seconds(60)) } catch { break }
                        if model.error.isEmpty && !model.pending { await model.refresh() }
                    }
                }
                .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                    Task { if !model.pending { await model.refresh() } }
                }
        }
        .defaultSize(width: 1080, height: 740)
        .handlesExternalEvents(matching: [overviewURL])
        .commands {
            CommandMenu("Tracker") {
                Button("立即查询") { model.action(["run"]) }.keyboardShortcut("r").disabled(!model.canQuery || model.pending)
                Button("刷新界面") { Task { await model.refresh() } }.keyboardShortcut("r", modifiers: [.command, .shift])
            }
        }

        MenuBarExtra("USCIS Tracker", systemImage: "checkmark.shield") {
            Button("打开 USCIS Tracker") {
                openWindow(id: "main")
                NSApp.activate(ignoringOtherApps: true)
            }
            if model.canQuery {
                Button(model.updateMode == .email ? "检查邮件" : "立即查询") { model.action(["run"]) }.disabled(model.pending)
                Button(model.paused ? "恢复后台任务" : "暂停后台任务") { model.action([model.paused ? "resume" : "pause"]) }
            } else {
                Button("在 USCIS 官网上查状态") { NSWorkspace.shared.open(publicStatusURL) }
            }
            Divider()
            Button("退出界面") { NSApp.terminate(nil) }.keyboardShortcut("q")
        }
    }
}

struct AppWindow: View {
    @ObservedObject var model: Model
    @LocalState private var importer = false
    @LocalState private var confirmUninstall = false
    @LocalState private var adding = false

    var body: some View {
        NavigationSplitView {
            List(Page.allCases, selection: $model.page) { item in
                Label(item.rawValue, systemImage: item.icon).tag(item)
            }
            .listStyle(.sidebar)
            .navigationSplitViewColumnWidth(min: 170, ideal: 188, max: 245)
            .safeAreaInset(edge: .bottom) {
                HStack(spacing: 7) {
                    Circle().fill(model.canQuery && model.workerEnabled && !model.paused ? Color.green : Color.secondary)
                        .frame(width: 7, height: 7)
                    Text(model.backgroundStatus)
                        .font(.caption)
                    Spacer()
                }.foregroundStyle(.secondary).padding(.horizontal, 15).padding(.vertical, 10)
            }
        } detail: {
            Group {
                switch model.page ?? .overview {
                case .overview: OverviewPage(model: model, addCase: showAddCase)
                case .timeline: TimelinePage(data: model.timeline)
                case .explorer: ExplorerPage(model: model)
                case .analysis: ReportsPage(model: model)
                case .settings: SettingsPage(model: model, addCase: showAddCase, uninstall: { confirmUninstall = true })
                }
            }
            .navigationTitle((model.page ?? .overview).rawValue)
            .task(id: model.page) {
                guard model.page == .analysis || model.page == .settings else { return }
                while !Task.isCancelled {
                    model.readModelRuntime()
                    do { try await Task.sleep(for: .seconds(1)) } catch { break }
                }
            }
            .safeAreaInset(edge: .bottom) {
                if !model.error.isEmpty || model.pending || !model.toast.isEmpty {
                    HStack {
                        if model.pending { ProgressView().controlSize(.small) }
                        Text(!model.error.isEmpty ? model.error : model.pending ? "正在处理，案件变化会先保存…" : model.toast)
                            .foregroundStyle(model.error.isEmpty ? Color.secondary : Color.red)
                            .textSelection(.enabled)
                        Spacer()
                        if !model.pending {
                            Button("关闭", systemImage: "xmark") { model.error = ""; model.toast = "" }
                                .labelStyle(.iconOnly).buttonStyle(.plain)
                        }
                    }.padding(10).background(.regularMaterial)
                }
            }
            .toolbar {
                ToolbarItemGroup(placement: .primaryAction) {
                    Menu("导入", systemImage: "square.and.arrow.down") {
                        Button("JSON · 自动识别") { choose("auto") }
                        Button("JSON · 案件详情") { choose("account-detail") }
                        Button("JSON · 案件状态") { choose("account-status") }
                        Button("JSON · 正式 Case Status API") { choose("official") }
                        Button("USCIS 邮件 (.eml)") { choose("mail") }
                    }
                    if model.canQuery {
                        Button(model.updateMode == .email ? "检查邮件" : "立即查询", systemImage: "arrow.clockwise") {
                            model.action(["run"])
                        }.disabled(model.pending)
                    }
                }
            }
        }
        .fileImporter(isPresented: $importer, allowedContentTypes: model.importKind == "mail" ? [.emailMessage, .data] : [.json],
                      allowsMultipleSelection: model.importKind != "config" && model.importKind != "knowledge") { result in
            switch result {
            case .success(let urls): model.importFiles(urls, kind: model.importKind ?? "auto")
            case .failure(let error): model.error = error.localizedDescription
            }
        }
        .onChange(of: model.importKind) { _, value in if value != nil { importer = true } }
        .onChange(of: importer) { _, value in if !value { model.importKind = nil } }
        .sheet(isPresented: $adding) {
            AddCaseSheet(model: model) { receipt in
                adding = false
                model.page = .overview
                if model.updateMode == .official {
                    model.action(["run", "--receipt", receipt])
                } else {
                    Task { await model.refresh() }
                }
            }
        }
        .confirmationDialog("卸载后台服务？", isPresented: $confirmUninstall, titleVisibility: .visible) {
            Button("卸载后台服务", role: .destructive) { model.action(["uninstall"], setup: true) }
        } message: {
            Text("本机 JSON、分析和数据库会保留。")
        }
    }

    func choose(_ kind: String) {
        model.importKind = kind
        importer = true
    }

    func showAddCase() {
        model.error = ""
        adding = true
    }
}

struct OverviewPage: View {
    @ObservedObject var model: Model
    var addCase: () -> Void

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                HStack(alignment: .top, spacing: 16) {
                    VStack(alignment: .leading, spacing: 5) {
                        Text("案件概览").font(.largeTitle.weight(.semibold))
                        if !model.cases.isEmpty {
                            Label(model.backgroundStatus, systemImage: "clock")
                                .font(.subheadline).foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    if !model.cases.isEmpty {
                        Button("添加案件…", systemImage: "plus", action: addCase).disabled(model.pending)
                    }
                }
                if model.overview.isEmpty {
                    ProgressView()
                } else if model.cases.isEmpty {
                    ContentUnavailableView {
                        Label("添加你的第一个案件", systemImage: "tray")
                    } description: {
                        Text("准备好 USCIS 收件号即可。")
                    } actions: {
                        Button("添加案件…", action: addCase).buttonStyle(.borderedProminent).disabled(model.pending)
                    }.frame(maxWidth: .infinity, minHeight: 260)
                } else {
                    updateGuide
                }
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 233), spacing: 14)], alignment: .leading, spacing: 14) {
                    ForEach(model.cases, id: \.receiptKey) { data in
                        CaseCard(data: data, showWebCheck: model.updateMode != .official)
                    }
                }
                let notifications = records(model.overview["alerts"])
                if !notifications.isEmpty {
                    GroupBox("最近通知") {
                        ForEach(notifications, id: \.recordID) { row in
                            VStack(alignment: .leading, spacing: 5) {
                                Text(word(row["title"])).font(.headline)
                                Text(word(row["body"])).textSelection(.enabled)
                                Text(timestamp(row["created"])).font(.caption).foregroundStyle(.secondary)
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 5)
                            if row.recordID != notifications.last?.recordID { Divider() }
                        }
                    }
                }
            }.padding(24)
        }
    }

    private var updateGuide: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 10) {
                if model.updateMode == .official {
                    Text("通过 USCIS API 更新").font(.headline)
                    if model.workerEnabled && !model.paused {
                        Text("下次计划查询 · " + timestamp(model.overview["next"])).foregroundStyle(.secondary)
                    } else {
                        Text(model.paused ? "后台查询已暂停。你仍可立即查询。" : "可立即查询，或在 Settings 启用后台查询。")
                            .foregroundStyle(.secondary)
                    }
                    if records(model.settings["health"]).contains(where: { row in
                        word(row["source"]).hasPrefix("official/") && ["authentication", "forbidden"].contains(word(row["status"]))
                    }) {
                        Text("USCIS API 需要检查凭据或权限。请查看 Settings 的高级设置。").foregroundStyle(.orange)
                    }
                    Button("立即查询", systemImage: "arrow.clockwise") { model.action(["run"]) }
                        .buttonStyle(.borderedProminent).disabled(model.pending)
                    if model.cases.contains(where: { !($0["status"] is String) }) {
                        Link("去 USCIS 官网查询", destination: publicStatusURL)
                    }
                } else {
                    Text(model.cases.allSatisfy { !($0["newest"] is String) } ? "案件已添加，下一步查看状态" : "更新案件状态")
                        .font(.headline)
                    Text("点案件卡片上的按钮复制收件号并打开 USCIS，在网页粘贴后查询。")
                        .foregroundStyle(.secondary)
                    Text("目前未连接 USCIS API。要把案件数据存入 App 并生成分析，请导入本人取得的案件 JSON。")
                        .foregroundStyle(.secondary)
                    if model.updateMode == .email {
                        Text("邮件来源只提供提醒。").foregroundStyle(.secondary)
                    }
                    HStack {
                        Button("导入案件 JSON…", systemImage: "square.and.arrow.down") { model.importKind = "auto" }.disabled(model.pending)
                        Link("登录 myUSCIS", destination: URL(string: "https://myaccount.uscis.gov/")!)
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(5)
        }
    }
}

extension Dictionary where Key == String, Value == Any {
    var receiptKey: String { self["receipt"] as? String ?? "" }
    var recordID: Int { self["id"] as? Int ?? -1 }
}

struct CaseCard: View {
    let data: Record
    let showWebCheck: Bool
    var body: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text(word(data["form"], fallback: "表格待识别")).font(.title2.weight(.semibold))
                    Spacer()
                    if data["status"] is String && data["stale"] as? Bool == true {
                        Text("待更新").font(.caption).foregroundStyle(.orange)
                    }
                }
                Text(word(data["receipt"])).font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary).textSelection(.enabled)
                Text(word(data["status"], fallback: "暂无案件状态")).font(.headline)
                    .frame(minHeight: 38, alignment: .topLeading)
                if data["status"] is String {
                    Text(word(data["status_source"])).font(.caption).foregroundStyle(.secondary)
                }
                if showWebCheck {
                    Button("复制号码并打开 USCIS", systemImage: "arrow.up.right.square") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(data.receiptKey, forType: .string)
                        NSWorkspace.shared.open(publicStatusURL)
                    }
                }
                if data["newest"] is String || data["status"] is String || data["submitted"] is String {
                    Divider()
                    metric("USCIS 收件日期", word(data["submitted"], fallback: "待获取"))
                    metric("Service Center", word(data["center"]))
                    metric("Event Code", word(data["event_code"]))
                    metric("USCIS 后台更新", timestamp(data["uscis"]))
                    metric("最近成功获取", timestamp(data["newest"]))
                    metric("账户详情获取", timestamp(data["internal_observed"]))
                    metric("距收件 / 后台更新", "\(word(data["filed_days"])) / \(word(data["updated_days"])) 天")
                }
            }.padding(6).frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    func metric(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.subheadline).textSelection(.enabled)
        }
    }
}

struct TimelinePage: View {
    let data: Record
    @LocalState private var receipt: String?
    var body: some View {
        let cases = records(data["cases"])
        let selected = cases.first { $0.receiptKey == receipt } ?? cases.first
        let selection = Binding(get: { selected?.receiptKey ?? "" }, set: { receipt = $0 })
        VStack(alignment: .leading, spacing: 14) {
            if !cases.isEmpty {
                Picker("案件", selection: selection) {
                    ForEach(cases, id: \.receiptKey) { row in
                        Text("\(word(row["form"], fallback: "表格待识别")) · \(row.receiptKey)").tag(row.receiptKey)
                    }
                }
            }
            List {
                Section("USCIS 事件与历史参考") {
                    let rows = records(selected?["events"]).sorted { word($0["at"]) > word($1["at"]) }
                    ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                        event(word(row["label"]), value: row["at"], source: "\(word(row["source"])) · \(word(row["confidence"]))")
                    }
                }
                Section("字段变化") {
                    ForEach(records(selected?["changes"]).reversed(), id: \.recordID) { row in
                        DisclosureGroup {
                            ForEach(Array(records(row["diff"]).enumerated()), id: \.offset) { _, delta in
                                VStack(alignment: .leading) {
                                    Text((delta["path"] as? [String] ?? []).joined(separator: ".")).font(.system(.subheadline, design: .monospaced))
                                    Text("\(pretty(delta["before"])) → \(pretty(delta["after"]))")
                                        .foregroundStyle(.secondary).textSelection(.enabled)
                                }.padding(.vertical, 3)
                            }
                        } label: {
                            event((row["flags"] as? [String] ?? []).joined(separator: " · "),
                                  value: row["observed"], source: word(row["source"]))
                        }
                    }
                }
                Section("通知邮件") {
                    ForEach(Array(records(data["mail"]).filter {
                        let receipt = $0["receipt"] as? String
                        return receipt == selected?["receipt"] as? String || receipt == nil
                    }.enumerated()), id: \.offset) { _, row in
                        event(word(row["kind"]), value: row["sent"] ?? row["observed"],
                              source: row["receipt"] is NSNull ? "案件未标明" : word(row["sender"]))
                    }
                }
            }.listStyle(.inset(alternatesRowBackgrounds: true))
        }.padding(20)
    }

    private func event(_ title: String, value: Any?, source: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title.isEmpty ? "快照观察" : title).font(.headline)
            Text(timestamp(value) + "  ·  " + source).font(.subheadline).foregroundStyle(.secondary)
            if let value = value as? String, value.contains("T") { Text(value).font(.caption.monospaced()).foregroundStyle(.secondary) }
        }.padding(.vertical, 4)
    }
}

enum Mark: String {
    case same = "", added = "新增", removed = "删除", changed = "修改"
    var color: Color {
        switch self {
        case .same: .secondary
        case .added: .green
        case .removed: .red
        case .changed: .orange
        }
    }
    var icon: String {
        switch self {
        case .same: "minus"
        case .added: "plus.circle.fill"
        case .removed: "minus.circle.fill"
        case .changed: "pencil.circle.fill"
        }
    }
}

struct JSONNode: Identifiable {
    let id: String
    let key: String
    let oldValue: String?
    let newValue: String?
    let mark: Mark
    var children: [JSONNode]

    func filtered(_ query: String) -> JSONNode? {
        if query.isEmpty || key.localizedCaseInsensitiveContains(query)
            || oldValue?.localizedCaseInsensitiveContains(query) == true
            || newValue?.localizedCaseInsensitiveContains(query) == true { return self }
        var node = self
        node.children = children.compactMap { $0.filtered(query) }
        return node.children.isEmpty ? nil : node
    }
}

func normalizedJSON(_ value: Any) -> Any {
    if let object = value as? Record { return object.mapValues(normalizedJSON) }
    if let array = value as? [Any] { return array.map(normalizedJSON).sorted { pretty($0) < pretty($1) } }
    return value
}

func comparisonPairs(_ left: [Any], _ right: [Any]) -> [(Any?, Any?)] {
    var old = left
    var new = [Any]()
    var pairs = [(Any?, Any?)]()
    for candidate in right {
        let signature = pretty(normalizedJSON(candidate))
        if let match = old.firstIndex(where: { pretty(normalizedJSON($0)) == signature }) {
            pairs.append((old.remove(at: match), candidate))
        } else { new.append(candidate) }
    }
    for candidate in new {
        let item = record(candidate)
        let identity = ["eventId", "noticeId", "documentId", "id"].compactMap { key in
            item[key].map { (key, pretty($0)) }
        }.first
        if let identity, let match = old.firstIndex(where: { row in
            record(row)[identity.0].map { pretty($0) == identity.1 } ?? false
        }) {
            pairs.append((old.remove(at: match), candidate))
        } else { pairs.append((nil, candidate)) }
    }
    return pairs + old.map { ($0, nil) }
}

func jsonTree(_ key: String, path: [String], before: Any?, after: Any?) -> JSONNode {
    let mark: Mark
    if before == nil { mark = .added }
    else if after == nil { mark = .removed }
    else if let before, let after, pretty(normalizedJSON(before)) == pretty(normalizedJSON(after)) { mark = .same }
    else { mark = .changed }
    let id = path.map { $0.replacingOccurrences(of: "/", with: "~1") }.joined(separator: "/")
    let children: [JSONNode]
    var showContainers = false
    if (before == nil || before is Record), (after == nil || after is Record), before is Record || after is Record {
        let left = record(before), right = record(after)
        children = Set(left.keys).union(right.keys).sorted().map {
            jsonTree($0, path: path + [$0], before: left[$0], after: right[$0])
        }
        showContainers = true
    } else if (before == nil || before is [Any]), (after == nil || after is [Any]), before is [Any] || after is [Any] {
        children = comparisonPairs(before as? [Any] ?? [], after as? [Any] ?? []).enumerated().map { index, pair in
            jsonTree("[\(index)]", path: path + ["[\(index)]"], before: pair.0, after: pair.1)
        }
        showContainers = true
    } else { children = [] }
    return JSONNode(id: id, key: key, oldValue: showContainers ? nil : before.map { pretty($0) },
                    newValue: showContainers ? nil : after.map { pretty($0) }, mark: mark, children: children)
}

struct ExplorerPage: View {
    @ObservedObject var model: Model
    @LocalState private var latest = -1
    @LocalState private var compare = -1
    @LocalState private var query = ""
    @LocalState private var displayRaw = false
    @LocalState private var current: Record = [:]
    @LocalState private var prior: Record = [:]
    @LocalState private var expanded: Set<String> = ["data", "case_status"]
    @LocalState private var receipt = "all"

    var selectable: [Record] { model.snapshots.filter { receipt == "all" || $0.receiptKey == receipt } }
    var comparisonOptions: [Record] {
        guard let selection = model.snapshots.first(where: { $0.recordID == latest }) else { return [] }
        return selectable.filter { $0.recordID != latest && $0.receiptKey == selection.receiptKey && word($0["source"]) == word(selection["source"]) }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Picker("案件", selection: $receipt) {
                    Text("全部").tag("all")
                    ForEach(records(model.overview["cases"]), id: \.receiptKey) { row in
                        Text(word(row["form"])).tag(row.receiptKey)
                    }
                }.frame(maxWidth: 155)
                Picker("版本", selection: $latest) {
                    Text("选择 JSON").tag(-1)
                    ForEach(selectable, id: \.recordID) { row in Text(snapshotLabel(row)).tag(row.recordID) }
                }
                Spacer()
                Toggle("原始 JSON", isOn: $displayRaw).toggleStyle(.button)
            }
            if latest != -1 {
                HStack {
                    Picker("对比基线", selection: $compare) {
                        Text("无").tag(-1)
                        ForEach(comparisonOptions, id: \.recordID) { row in
                            Text(snapshotLabel(row)).tag(row.recordID)
                        }
                    }
                    Spacer()
                    TextField("搜索字段或值", text: $query).textFieldStyle(.roundedBorder).frame(maxWidth: 235)
                }
            }
            if current.isEmpty {
                ContentUnavailableView("暂无 JSON", systemImage: "curlybraces", description: Text("从工具栏导入案件响应 JSON。"))
            } else if displayRaw {
                ScrollView([.horizontal, .vertical]) {
                    Text(word(current["raw"])).font(.system(.body, design: .monospaced))
                        .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }
            } else {
                let currentValue = parsedRecord(current["raw"])
                let before = compare == -1 || prior.isEmpty ? currentValue : parsedRecord(prior["raw"])
                let view = jsonTree("JSON", path: [], before: before, after: currentValue)
                if compare != -1 {
                    HStack(spacing: 14) {
                        ForEach([Mark.added, .removed, .changed], id: \.rawValue) {
                            Label($0.rawValue, systemImage: $0.icon).foregroundStyle($0.color)
                        }
                    }.font(.caption).padding(.vertical, 3)
                }
                if let filtered = view.filtered(query) {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 2) {
                            ForEach(filtered.children) { entry in
                                JSONRow(node: entry, level: 0, searching: !query.isEmpty, expanded: $expanded)
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                } else {
                    ContentUnavailableView("找不到匹配字段", systemImage: "magnifyingglass")
                }
            }
        }.padding(20)
            .onAppear { if latest == -1 { latest = selectable.first?.recordID ?? -1 } }
            .onChange(of: model.snapshots.count) { _, _ in if latest == -1 { latest = selectable.first?.recordID ?? -1 } }
            .onChange(of: receipt) { _, _ in latest = selectable.first?.recordID ?? -1 }
            .onChange(of: latest) { _, _ in compare = -1; prior = [:] }
            .task(id: latest) {
                let id = latest
                current = [:]
                if id != -1, let result = await model.invoke(["view", "snapshot", String(id)]), latest == id { current = result }
            }
            .task(id: compare) {
                let id = compare
                prior = [:]
                if id != -1, let result = await model.invoke(["view", "snapshot", String(id)]), compare == id { prior = result }
            }
    }

    func snapshotLabel(_ row: Record) -> String {
        let form = records(model.overview["cases"]).first { $0.receiptKey == row.receiptKey }
        return "\(word(form?["form"])) · \(word(row["source"])) · \(timestamp(row["acquired"]))"
    }
}

struct JSONRow: View {
    let node: JSONNode
    let level: Int
    let searching: Bool
    @Binding var expanded: Set<String>
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .top, spacing: 6) {
                if !node.children.isEmpty {
                    Button {
                        if expanded.contains(node.id) { expanded.remove(node.id) }
                        else { expanded.insert(node.id) }
                    } label: {
                        Image(systemName: expanded.contains(node.id) || searching ? "chevron.down" : "chevron.right")
                            .frame(width: 13, height: 15)
                    }.buttonStyle(.plain)
                    .accessibilityLabel((expanded.contains(node.id) ? "收起" : "展开") + node.key)
                } else { Color.clear.frame(width: 13, height: 15) }
                if node.mark != .same { Image(systemName: node.mark.icon).foregroundStyle(node.mark.color).help(node.mark.rawValue) }
                Text(node.key).font(.system(.body, design: .monospaced)).textSelection(.enabled).foregroundStyle(node.mark.color)
                if let text = node.newValue ?? node.oldValue {
                    if node.mark == .changed, let old = node.oldValue {
                        Text(old).strikethrough().foregroundStyle(.red).textSelection(.enabled)
                        Image(systemName: "arrow.right").font(.caption2).foregroundStyle(.secondary)
                    }
                    Text(text).font(.system(.body, design: .monospaced))
                        .strikethrough(node.mark == .removed).foregroundStyle(node.mark == .same ? Color.primary : node.mark.color)
                        .textSelection(.enabled)
                }
                Spacer(minLength: 2)
            }
            .padding(.leading, CGFloat(level * 17))
            .padding(.vertical, 3)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(node.mark == .same ? Color.clear : node.mark.color.opacity(0.075), in: RoundedRectangle(cornerRadius: 4))
            if searching || expanded.contains(node.id) {
                ForEach(node.children) { child in
                    JSONRow(node: child, level: level + 1, searching: searching, expanded: $expanded)
                }
            }
        }
    }
}

func memorySize(_ value: Any?) -> String {
    guard let count = value as? NSNumber else { return "—" }
    let gib = count.doubleValue / 1_073_741_824
    return gib >= 1 ? String(format: "%.2f GiB", gib) : String(format: "%.0f MiB", gib * 1024)
}

func metricNumber(_ value: Any?, suffix: String) -> String {
    guard let count = value as? NSNumber else { return "—" }
    return String(format: "%.2f %@", count.doubleValue, suffix)
}

struct ReviewSelection: Identifiable {
    let id: Int
}

struct ChatGPTReviewSheet: View {
    @ObservedObject var model: Model
    let run: Int
    var onSaved: (Int) -> Void
    @Environment(\.dismiss) private var dismiss
    @LocalState private var preview: Record = [:]
    @LocalState private var connected = false
    @LocalState private var busy = false
    @LocalState private var status = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("用 ChatGPT 复核").font(.title2.weight(.semibold))
            Text("使用你的 ChatGPT 套餐。点发送后，OpenAI 会处理下方的脱敏摘要。")
            Text("原始 USCIS JSON、身份信息和本地 Qwen 报告留在 Mac。")
                .foregroundStyle(.secondary)
            if let blob = preview["payload"],
               let json = try? JSONSerialization.data(withJSONObject: blob, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]),
               let text = String(data: json, encoding: .utf8) {
                GroupBox("将发送的摘要") {
                    ScrollView {
                        Text(text).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(height: 230)
                }
            }
            if connected {
                Label(word(preview["account"], fallback: "已授权使用 ChatGPT 套餐"), systemImage: "checkmark.circle")
                    .foregroundStyle(.secondary)
            }
            if busy || !status.isEmpty {
                HStack(spacing: 8) {
                    if busy { ProgressView().controlSize(.small) }
                    Text(status).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }
            HStack {
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Spacer()
                if !connected {
                    Button("Continue with ChatGPT") { authorize() }
                        .buttonStyle(.borderedProminent)
                        .disabled(busy)
                } else {
                    Button("发送脱敏摘要并复核") { send() }
                        .buttonStyle(.borderedProminent)
                        .disabled(busy || !(preview["fingerprint"] is String))
                }
            }
        }.padding(22).frame(width: 600)
            .task { await loadPreview() }
    }

    func loadPreview() async {
        busy = true
        status = "正在生成本机预览…"
        defer { busy = false }
        if let result = await model.invoke(["chatgpt", "preview", String(run)]) {
            if let message = result["review_error"] as? String { status = message; return }
            preview = result
            connected = result["connected"] as? Bool ?? false
            status = ""
        } else {
            status = model.error
        }
    }

    func authorize() {
        busy = true
        status = "请在浏览器完成 OpenAI 登录和套餐授权。"
        Task {
            let result = await model.invoke(["chatgpt", "sign-in"])
            if result?["connected"] as? Bool == true {
                await loadPreview()
            } else {
                status = word(result?["review_error"], fallback: model.error.isEmpty ? "登录未完成" : model.error)
                busy = false
            }
        }
    }

    func send() {
        guard let fingerprint = preview["fingerprint"] as? String else { return }
        busy = true
        status = "ChatGPT 正在复核…"
        Task {
            defer { busy = false }
            let result = await model.invoke(["chatgpt", "review", String(run), fingerprint])
            if let id = result?["id"] as? Int {
                if let data = await model.invoke(["view", "reports"]) { model.reports = records(data["items"]) }
                onSaved(id)
                dismiss()
            } else {
                if result?["kind"] as? String == "login" { connected = false }
                status = word(result?["review_error"], fallback: model.error.isEmpty ? "复核未完成" : model.error)
            }
        }
    }
}

struct ChatGPTAccountSettings: View {
    @ObservedObject var model: Model
    @LocalState private var account: Record = [:]
    @LocalState private var note = ""
    @LocalState private var busy = false

    var body: some View {
        LabeledContent("授权账户", value: account["connected"] as? Bool == true ?
                       word(account["account"], fallback: "已授权") : "未连接")
        Text("完成本地 Qwen 报告后，通过报告里的「用 ChatGPT 复核」手动授权或发起复核。")
            .foregroundStyle(.secondary)
        if account["connected"] as? Bool == true {
            Button("断开 ChatGPT") {
                busy = true
                Task {
                    let response = await model.invoke(["chatgpt", "sign-out"])
                    note = word(response?["status"], fallback: word(response?["review_error"], fallback: model.error))
                    if response?["connected"] as? Bool == false { account = [:] }
                    busy = false
                }
            }.disabled(busy)
        }
        if !note.isEmpty { Text(note).foregroundStyle(.secondary) }
        Color.clear.frame(height: 0).task {
            if previewDataPath == nil, let response = await model.invoke(["chatgpt", "status"]) { account = response }
        }
    }
}

struct ReportsPage: View {
    @ObservedObject var model: Model
    @LocalState private var selected = -1
    @LocalState private var attempt = -1
    @LocalState private var review: ReviewSelection? = nil
    var selectedReport: Record? { model.reports.first { $0.recordID == selected } ?? model.reports.first }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                let live = model.modelRuntime["running"] as? Bool == true
                Label(live ? word(model.modelRuntime["phase"], fallback: "推理中") : model.modelState,
                      systemImage: live ? "cpu.fill" : "cpu")
                    .foregroundStyle(live ? Color.accentColor : Color.secondary)
                if live {
                    Text("当前 \(memorySize(model.modelRuntime["process_bytes"])) · GPU \(memorySize(model.modelRuntime["gpu_bytes"]))")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
            }
            if let latest = selectedReport {
                HStack {
                    Picker("报告", selection: $selected) {
                        ForEach(model.reports, id: \.recordID) { row in
                            Text("#\(row.recordID)  \(timestamp(row["started"]))").tag(row.recordID)
                        }
                    }.frame(maxWidth: 350)
                    Spacer()
                    if latest["local_needed"] as? Bool == true {
                        Button("重新用 Qwen 分析", systemImage: "arrow.trianglehead.clockwise") { model.analyze(latest.recordID) }
                            .disabled(model.analyzing || model.modelRuntime["running"] as? Bool == true)
                    } else {
                        Label("无变化 · Python", systemImage: "checkmark.circle").foregroundStyle(.secondary)
                    }
                    if latest["can_review"] as? Bool == true {
                        Button("用 ChatGPT 复核", systemImage: "bubble.left.and.text.bubble.right") {
                            review = ReviewSelection(id: latest.recordID)
                        }
                        .disabled(previewDataPath != nil)
                    }
                }
                reportBody(latest)
            } else {
                ContentUnavailableView("暂无分析报告", systemImage: "text.magnifyingglass",
                                       description: Text("导入或成功读取案件 JSON 后，会生成本地中文规则报告。"))
            }
        }.padding(20)
            .onAppear { if selected == -1 { selected = model.reports.first?.recordID ?? -1 } }
            .onChange(of: model.reports.count) { _, _ in if selected == -1 { selected = model.reports.first?.recordID ?? -1 } }
            .onChange(of: selected) { _, _ in attempt = -1 }
            .sheet(item: $review) { selected in
                ChatGPTReviewSheet(model: model, run: selected.id) { attempt = $0 }
            }
    }

    @ViewBuilder
    func reportBody(_ report: Record) -> some View {
        let all = records(report["ai"])
        let recentLocal = all.first { word($0["backend"]) != "chatgpt-oauth" }
        let selectedAttempt = all.first { $0.recordID == attempt } ?? recentLocal ?? all.first
        let document = parsedRecord(selectedAttempt?["body"])
        let assessment = record(document["assessment"])
        let ruleReport = record(report["report"])
        ScrollView {
            VStack(alignment: .leading, spacing: 17) {
                if let chosen = selectedAttempt {
                    versionPicker(chosen, all: all)
                    let numbers = parsedRecord(chosen["usage"])
                    if word(chosen["backend"]) == "chatgpt-oauth" {
                        Text("\(word(numbers["model"])) · \(metricNumber(numbers["wall_s"], suffix: "s")) · 输入 \(word(numbers["input_tokens"])) / 输出 \(word(numbers["output_tokens"])) tokens")
                            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    } else if !numbers.isEmpty { measurements(numbers) }
                    if assessment.isEmpty {
                        Text(word(chosen["body"])).textSelection(.enabled)
                    } else {
                        Text(word(assessment["summary"])).font(.title3.weight(.semibold)).textSelection(.enabled)
                        reportSections(assessment)
                        sources(chosen, evidence: record(document["evidence"]))
                    }
                    Divider()
                } else if report["local_needed"] as? Bool == true {
                    Label("等待本地深度分析", systemImage: "hourglass").foregroundStyle(.secondary)
                }
                fieldChanges(records(report["changes"]))
                Text("确定性规则与历史关联").font(.title3.weight(.semibold))
                Text(word(ruleReport["local"])).lineSpacing(4).textSelection(.enabled)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 12)
        }
    }

    func backendLabel(_ row: Record) -> String {
        word(row["backend"]) == "chatgpt-oauth" ? "ChatGPT 复核" : "本地 Qwen"
    }

    func versionPicker(_ chosen: Record, all: [Record]) -> some View {
        HStack {
            Label(backendLabel(chosen), systemImage: "text.magnifyingglass")
            let states = ["complete": "已完成", "deferred": "已延后", "error": "等待重试", "stopped": "已停止"]
            Text(states[word(chosen["status"])] ?? word(chosen["status"]))
            if all.count > 1 {
                Picker("分析版本", selection: $attempt) {
                    Text("最近本地报告").tag(-1)
                    ForEach(all, id: \.recordID) { row in
                        Text(backendLabel(row) + " · " + timestamp(row["created"])).tag(row.recordID)
                    }
                }
            }
        }.foregroundStyle(.secondary)
    }

    func measurements(_ value: Record) -> some View {
        GroupBox("本次推理") {
            Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 6) {
                GridRow {
                    Text("耗时"); Text(metricNumber(value["wall_s"], suffix: "s"))
                    Text("首 Token"); Text(metricNumber(value["first_token_s"], suffix: "s"))
                }
                GridRow {
                    Text("输入 / 输出"); Text("\(word(value["input_tokens"])) / \(word(value["output_tokens"]))")
                    Text("输出速度"); Text(metricNumber(value["output_tokens_s"], suffix: "tok/s"))
                }
                GridRow {
                    Text("物理内存峰值"); Text(memorySize(value["process_peak_footprint_bytes"]))
                    Text("Ollama GPU"); Text(memorySize(value["ollama_peak_gpu_bytes"]))
                }
                GridRow {
                    Text("冷加载"); Text(metricNumber(value["model_load_s"], suffix: "s"))
                    Text("卸载"); Text(value["confirmed_unloaded"] as? Bool == true ? "已确认" : "未确认")
                }
            }.font(.caption.monospacedDigit()).frame(maxWidth: .infinity, alignment: .leading).padding(3)
        }
    }

    @ViewBuilder
    func reportSections(_ content: Record) -> some View {
        let sections = [
            ("confirmed_facts", "模型对快照事实的归纳"), ("field_explanations", "字段变化的含义"),
            ("possible_mechanisms", "可能的内部机制"), ("stages", "各案可能的审批阶段"),
            ("processing_impact", "对后续的潜在影响"), ("anomalies", "异常信号"),
            ("actions", "需要核对或采取的行动"), ("uncertainty", "无法确认的信息")
        ]
        ForEach(sections, id: \.0) { key, title in
            Text(title).font(.headline)
            let items = records(content[key])
            if items.isEmpty {
                Text("本次未列出可支持的事项。").foregroundStyle(.secondary)
            }
            ForEach(Array(items.enumerated()), id: \.offset) { _, row in
                VStack(alignment: .leading, spacing: 4) {
                    let label = [row["form"] as? String, row["field"] as? String, row["confidence"] as? String]
                        .compactMap { $0 }.joined(separator: " · ")
                    if !label.isEmpty { Text(label).font(.caption.weight(.semibold)).foregroundStyle(.secondary) }
                    Text(word(row["text"])).textSelection(.enabled)
                    if let refs = row["refs"] as? [String], !refs.isEmpty {
                        Text(refs.joined(separator: " · ")).font(.caption.monospaced()).foregroundStyle(.secondary)
                    }
                }
            }
        }
    }

    @ViewBuilder
    func sources(_ selected: Record, evidence: Record) -> some View {
        if let raw = jsonData(selected["sources"]) {
            let refs = records(try? JSONSerialization.jsonObject(with: raw))
            if !refs.isEmpty {
                DisclosureGroup("参考资料与来源") {
                    ForEach(Array(refs.enumerated()), id: \.offset) { _, ref in
                        let label = "\(word(ref["id"])) · \(word(ref["title"]))"
                        VStack(alignment: .leading) {
                            if let rawURL = ref["url"] as? String, let url = URL(string: rawURL), url.scheme == "https" {
                                Link(label, destination: url)
                            } else {
                                Text(label)
                            }
                            Text("\(word(ref["kind"])) · \(word(ref["date"])) · 可信度 \(word(ref["confidence"]))")
                                .font(.caption).foregroundStyle(.secondary)
                        }.padding(.vertical, 3)
                    }
                }
            }
        }
        if !evidence.isEmpty {
            DisclosureGroup("快照证据编号") {
                ForEach(evidence.keys.sorted(), id: \.self) { key in
                    let row = record(evidence[key])
                    Text("\(key) · \(word(row["form"])) · \(word(row["source"])) · \(timestamp(row["acquired"]))")
                        .font(.caption.monospacedDigit()).textSelection(.enabled)
                }
            }
        }
    }

    @ViewBuilder
    func fieldChanges(_ changes: [Record]) -> some View {
        if !changes.isEmpty {
            DisclosureGroup("变化前后对比 · \(changes.count) 项") {
                ForEach(Array(changes.enumerated()), id: \.offset) { _, change in
                    VStack(alignment: .leading, spacing: 5) {
                        Text("\(word(change["form"])) · \(word(change["path"]))").font(.system(.subheadline, design: .monospaced))
                        Grid(alignment: .leading, horizontalSpacing: 10) {
                            GridRow { Text("之前").foregroundStyle(.secondary); Text(pretty(change["before"])).foregroundStyle(.red) }
                            GridRow { Text("之后").foregroundStyle(.secondary); Text(pretty(change["after"])).foregroundStyle(.green) }
                        }.textSelection(.enabled)
                    }.padding(.vertical, 4)
                    Divider()
                }
            }
        }
    }
}

struct AddCaseSheet: View {
    @ObservedObject var model: Model
    var added: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @FocusState private var focused: Bool
    @LocalState private var receipt = ""

    private var normalizedReceipt: String {
        receipt.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("添加 USCIS 案件").font(.title2.weight(.semibold))
            TextField("收件号", text: $receipt, prompt: Text("3 个字母 + 10 位数字"))
                .textFieldStyle(.roundedBorder)
                .focused($focused)
                .disabled(model.pending)
            if !model.error.isEmpty {
                Text(model.error).font(.callout).foregroundStyle(.red)
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction).disabled(model.pending)
                Button("添加案件") {
                    let number = normalizedReceipt
                    Task { if await model.addCase(number) { added(number) } }
                }.keyboardShortcut(.defaultAction)
                    .disabled(model.pending || normalizedReceipt.range(of: "^[A-Z]{3}[0-9]{10}$", options: .regularExpression) == nil)
            }
        }
        .padding(22)
        .frame(width: 380)
        .onAppear { focused = true }
        .interactiveDismissDisabled(model.pending)
    }
}

struct SettingsPage: View {
    @ObservedObject var model: Model
    var addCase: () -> Void
    var uninstall: () -> Void
    @LocalState private var advanced = false

    var body: some View {
        Form {
            Section("案件") {
                ForEach(model.cases, id: \.receiptKey) { item in
                    LabeledContent(word(item["form"], fallback: "表格待识别"), value: item.receiptKey)
                }
                Button("添加案件…", systemImage: "plus", action: addCase).disabled(model.pending)
            }
            Section("更新与通知") {
                LabeledContent("更新方式", value: model.updateMode.label)
                LabeledContent("后台服务", value: model.backgroundStatus)
                if model.canQuery {
                    if !model.workerEnabled {
                        Button("启用后台任务") { model.action(["install"], setup: true) }.disabled(model.pending)
                    } else {
                        Button(model.paused ? "恢复后台任务" : "暂停后台任务") {
                            model.action([model.paused ? "resume" : "pause"])
                        }.disabled(model.pending)
                    }
                }
                Button("允许系统通知") {
                    UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
                }
            }
            Section {
                Toggle("显示高级设置", isOn: $advanced).toggleStyle(.switch)
            }
            if advanced {
                AdvancedSettings(model: model, uninstall: uninstall)
            }
        }.formStyle(.grouped)
    }
}

struct AdvancedSettings: View {
    @ObservedObject var model: Model
    var uninstall: () -> Void
    @LocalState private var localAIEnabled: Bool
    @LocalState private var nightQuiet: Bool
    @LocalState private var power: String
    @LocalState private var context: Int
    @LocalState private var email: String
    @LocalState private var mailLabel: String
    @LocalState private var client: String
    @LocalState private var stateURL: String
    @LocalState private var tokenURL: String
    @LocalState private var approved = false

    init(model: Model, uninstall: @escaping () -> Void) {
        self.model = model
        self.uninstall = uninstall
        let ai = record(model.settings["ai"])
        _localAIEnabled = LocalState(wrappedValue: ai["enabled"] as? Bool ?? true)
        _nightQuiet = LocalState(wrappedValue: ai["quiet"] as? Bool ?? true)
        _power = LocalState(wrappedValue: word(ai["low_power"], fallback: "defer"))
        _context = LocalState(wrappedValue: ai["context"] as? Int ?? 16384)
        let settings = record(model.settings["settings"])
        let mail = record(settings["gmail"])
        _email = LocalState(wrappedValue: word(mail["email"], fallback: ""))
        _mailLabel = LocalState(wrappedValue: word(mail["label"], fallback: "USCIS-Tracker"))
        let api = record(settings["official"])
        _client = LocalState(wrappedValue: word(api["client_id"], fallback: ""))
        _stateURL = LocalState(wrappedValue: word(api["base_url"], fallback: ""))
        _tokenURL = LocalState(wrappedValue: word(api["token_url"], fallback: ""))
    }

    var body: some View {
        Group {
            Section("后台服务与登录启动") {
                LabeledContent("LaunchAgent", value: model.workerEnabled ? "已注册" : "未注册")
                LabeledContent("计划", value: "Pacific Time · 每两小时整点 · 20:00 汇总")
                Button(model.workerEnabled ? "重新注册后台与登录启动" : "安装后台与登录启动") {
                    model.action(["install"], setup: true)
                }.disabled(model.pending)
                if model.workerEnabled { Button("卸载后台与登录启动", role: .destructive, action: uninstall) }
            }

            Section("USCIS 账号和 API") {
                Text(word(model.settings["account"])).foregroundStyle(.secondary)
                Link("打开 USCIS 登录", destination: URL(string: "https://myaccount.uscis.gov/")!)
                Link("公开查询页面", destination: publicStatusURL)
                Link("正式 Case Status API 授权", destination: URL(string: "https://developer.uscis.gov/api/case-status")!)
                DisclosureGroup("配置已授权的生产 API") {
                    TextField("Client ID", text: $client)
                    TextField("获批的 API Base URL", text: $stateURL)
                    TextField("获批的 OAuth Token URL", text: $tokenURL)
                    Text("在钥匙串访问中添加 com.chuxuanfu.uscis-tracker.official。账户填 Client ID，密码填 Client Secret。")
                        .font(.caption).foregroundStyle(.secondary)
                    Toggle("我已收到 USCIS 生产访问批准", isOn: $approved)
                    controls("official", commands: [client, stateURL, tokenURL, "production-approved"],
                             disabled: !approved || client.isEmpty || stateURL.isEmpty || tokenURL.isEmpty)
                }
            }

            Section("USCIS 邮件") {
                TextField("Gmail 地址", text: $email)
                TextField("Gmail 专用标签", text: $mailLabel)
                Text("仅扫描启用 IMAP 的专用 Gmail 标签。将 App Password 保存在钥匙串 com.chuxuanfu.uscis-tracker.gmail，账户使用 Gmail 地址。也可导入 .eml。")
                    .font(.caption).foregroundStyle(.secondary)
                controls("gmail", commands: [email, mailLabel], disabled: email.isEmpty || mailLabel.isEmpty)
            }

            Section("本地深度分析") {
                LabeledContent("模型", value: word(model.modelInfo["name"], fallback: "qwen4:35b-a3b-nvfp4"))
                LabeledContent("量化", value: word(model.modelInfo["quantization"]))
                LabeledContent("模型文件", value: memorySize(model.modelInfo["bytes"]))
                LabeledContent("推理状态", value: model.modelRuntime["running"] as? Bool == true ?
                               word(model.modelRuntime["phase"], fallback: "推理中") : model.modelState)
                LabeledContent("当前模型进程 / GPU", value: "\(memorySize(model.modelRuntime["process_bytes"])) / \(memorySize(model.modelRuntime["gpu_bytes"]))")
                LabeledContent("硬件", value: "\(word(model.modelInfo["chip"])) · \(memorySize(model.modelInfo["total_bytes"]))")
                LabeledContent("可回收内存估计 / 可用磁盘", value: "\(memorySize(model.modelInfo["estimated_reclaimable_bytes"])) / \(memorySize(model.modelInfo["disk_free_bytes"]))")
                LabeledContent("分析 LaunchAgent", value: model.aiEnabled ? "已注册" : "未注册")
                Toggle("启用本地深度分析", isOn: $localAIEnabled)
                    .disabled(model.modelInfo["can_use_mlx"] as? Bool == false)
                Toggle("22:00–07:00 Pacific Time 暂停自动推理", isOn: $nightQuiet)
                Picker("低功耗策略", selection: $power) {
                    Text("跟随 macOS，低电量时延后").tag("defer")
                    Text("始终使用精简上下文").tag("compact")
                    Text("标准").tag("normal")
                }
                Picker("上下文上限", selection: $context) {
                    Text("16,384 tokens").tag(16384)
                    Text("8,192 tokens").tag(8192)
                }
                Button("保存分析设置") {
                    model.action(["configure", "ai", localAIEnabled ? "on" : "off",
                                  nightQuiet ? "quiet" : "all-hours", power, String(context)])
                }.disabled(model.pending)
            }

            Section("ChatGPT 手动复核") {
                ChatGPTAccountSettings(model: model)
            }

            Section("数据和 Event Code 知识库") {
                Button("打开本地数据文件夹") {
                    if let dir = model.settings["data_path"] as? String { NSWorkspace.shared.open(URL(fileURLWithPath: dir)) }
                }
                Button("导入案件配置") { model.importKind = "config" }
                Button("导入知识库条目") { model.importKind = "knowledge" }
                let kb = record(model.settings["knowledge"])
                ForEach(kb.keys.sorted(), id: \.self) { code in
                    let item = record(kb[code])
                    DisclosureGroup("\(code) · \(word(item["confidence"]))") {
                        Text(word(item["meaning"])).textSelection(.enabled)
                        Text(word(item["scope"])).foregroundStyle(.secondary)
                        ForEach(Array(records(item["sources"]).enumerated()), id: \.offset) { _, ref in
                            if let raw = ref["url"] as? String, let url = URL(string: raw), url.scheme == "https" {
                                Link(word(ref["kind"]), destination: url)
                            } else { Text(word(ref["kind"])).foregroundStyle(.secondary) }
                        }
                    }
                }
            }
            if !records(model.settings["health"]).isEmpty {
                Section("来源状态") {
                    ForEach(Array(records(model.settings["health"]).enumerated()), id: \.offset) { _, row in
                        LabeledContent(word(row["source"]), value: word(row["detail"]))
                        if let retry = row["retry_at"] as? String { Text("最早重试 · " + timestamp(retry)).foregroundStyle(.secondary) }
                    }
                }
            }
        }
    }

    func controls(_ source: String, commands: [String], disabled: Bool) -> some View {
        HStack {
            Button("保存") { model.action(["configure", source] + commands) }.disabled(model.pending || disabled)
            Button("认证后重试") { model.action(["retry-auth", source]) }.disabled(model.pending)
            Button("停用") { model.action(["configure", source, "off"]) }.disabled(model.pending)
        }
    }
}
