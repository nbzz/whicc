import Foundation

struct GlossaryChange: Identifiable {
    let id = UUID()
    let ts: String
    let added: [String: String]
    let removed: [String]
}

struct GlossaryEntry: Identifiable, Equatable {
    let id: String
    var zh: String
    var en: String
    var source: String
    var hits: Int
    var added: String
    var category: String
}

/// File-backed glossary state. Same 4 files as the legacy overlay; same
/// field names so the Python side is unchanged.
@MainActor
final class GlossaryState: ObservableObject {

    @Published var isPaused: Bool = false
    @Published var entries: [GlossaryEntry] = []
    @Published var changes: [GlossaryChange] = []

    let glossaryPath: String
    let eventGlossaryPath: String
    let controlPath: String
    let changesPath: String

    private var pollTask: Task<Void, Never>?
    private var lastGlossaryMtime: TimeInterval = 0
    private var eventExpiresAt: TimeInterval?
    private var lastEventGlossaryMtime: TimeInterval = 0
    private var lastChangesSize: UInt64 = 0
    private var lastControlMtime: TimeInterval = 0

    init(glossaryDir: String, eventDir: String = AppPaths.runDir) {
        self.glossaryPath = (glossaryDir as NSString).appendingPathComponent("glossary.json")
        self.eventGlossaryPath = "\(eventDir)/event_glossary.json"
        self.controlPath = (glossaryDir as NSString).appendingPathComponent("_glossary_control.json")
        self.changesPath = (glossaryDir as NSString).appendingPathComponent("_glossary_changes.jsonl")
    }

    // MARK: - Lifecycle

    deinit { pollTask?.cancel() }

    func startPolling() {
        guard pollTask == nil else { return }
        loadGlossary()
        loadControl()
        loadChanges(all: true)
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
                self?.poll()
            }
        }
    }

    func stopPolling() {
        pollTask?.cancel()
        pollTask = nil
    }

    // MARK: - Toggle

    func togglePause() {
        isPaused.toggle()
        writeControl()
    }

    // MARK: - CRUD

    func addEntry(zh: String, en: String) -> Bool {
        updateEntry(oldZh: nil, newZh: zh, newEn: en)
    }

    func updateEntry(oldZh: String?, newZh: String, newEn: String) -> Bool {
        let zh = newZh.trimmingCharacters(in: .whitespacesAndNewlines)
        let en = newEn.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !zh.isEmpty, !en.isEmpty, var g = readGlossaryFile() else { return false }
        var zh2en = g["zh2en"] as? [String: String] ?? [:]
        var en2zh = g["en2zh"] as? [String: String] ?? [:]
        var meta = g["_meta"] as? [String: Any] ?? [:]

        // 两个方向都检查通过再替换，避免重命名失败时丢掉原词。
        if zh != oldZh && zh2en[zh] != nil { return false }
        if let owner = en2zh[en], owner != oldZh && owner != zh { return false }
        var info: [String: Any] = [:]
        if let oldZh {
            guard let oldEn = zh2en.removeValue(forKey: oldZh) else { return false }
            if en2zh[oldEn] == oldZh { en2zh.removeValue(forKey: oldEn) }
            info = meta.removeValue(forKey: oldZh) as? [String: Any] ?? [:]
        }
        zh2en[zh] = en
        en2zh[en] = zh
        info["source"] = "manual"
        info["added"] = info["added"] ?? Self.nowStr()
        info["last_used"] = Self.nowStr()
        info["hits"] = info["hits"] ?? 0
        meta[zh] = info
        g["zh2en"] = zh2en
        g["en2zh"] = en2zh
        g["_meta"] = meta
        return writeGlossaryFile(g)
    }

    func deleteEntry(zh: String) -> Bool {
        guard var g = readGlossaryFile(),
              var zh2en = g["zh2en"] as? [String: String],
              let en = zh2en.removeValue(forKey: zh) else { return false }
        var en2zh = g["en2zh"] as? [String: String] ?? [:]
        var meta = g["_meta"] as? [String: Any] ?? [:]
        if en2zh[en] == zh { en2zh.removeValue(forKey: en) }
        meta.removeValue(forKey: zh)
        g["zh2en"] = zh2en
        g["en2zh"] = en2zh
        g["_meta"] = meta
        return writeGlossaryFile(g)
    }

    func clearGlossary() -> Bool {
        guard var g = readGlossaryFile() else { return false }
        for key in ["en2zh", "zh2en", "_meta"] { g[key] = [String: String]() }
        return writeGlossaryFile(g)
    }

    // MARK: - Polling

    private func poll() {
        var glossaryChanged = eventExpiresAt.map { Date().timeIntervalSince1970 >= $0 } ?? false
        var controlChanged = false
        var changesChanged = false

        if let mtime = fileMtime(glossaryPath), mtime > lastGlossaryMtime {
            lastGlossaryMtime = mtime
            glossaryChanged = true
        }
        if let mtime = fileMtime(eventGlossaryPath), mtime > lastEventGlossaryMtime {
            lastEventGlossaryMtime = mtime
            glossaryChanged = true
        }
        if let mtime = fileMtime(controlPath), mtime > lastControlMtime {
            lastControlMtime = mtime
            controlChanged = true
        }
        if let size = fileSize(changesPath), size > lastChangesSize {
            lastChangesSize = size
            changesChanged = true
        }

        guard glossaryChanged || controlChanged || changesChanged else { return }

        Task { @MainActor [weak self] in
            guard let self else { return }
            if glossaryChanged { self.loadGlossary() }
            if controlChanged  { self.loadControl() }
            if changesChanged  { self.loadChanges(all: false) }
        }
    }

    private func loadGlossary() {
        guard let g = readGlossaryFile() else { return }
        let zh2en = g["zh2en"] as? [String: String] ?? [:]
        let meta = g["_meta"] as? [String: Any] ?? [:]

        let eventG = readEventGlossaryFile()
        let eventZh2en = eventG["zh2en"] as? [String: Any] ?? [:]
        let eventEn2zh = eventG["en2zh"] as? [String: Any] ?? [:]

        var seen = Set<String>()
        var list: [GlossaryEntry] = []

        for (zh, en) in zh2en {
            let m = meta[zh] as? [String: Any]
            list.append(GlossaryEntry(
                id: zh, zh: zh, en: en,
                source: m?["source"] as? String ?? "?",
                hits: m?["hits"] as? Int ?? 0,
                added: m?["added"] as? String ?? "",
                category: ""
            ))
            seen.insert(zh)
        }

        for (zh, value) in eventZh2en where !seen.contains(zh) {
            let (en, category, added) = parseEventEntry(value)
            list.append(GlossaryEntry(
                id: zh, zh: zh, en: en,
                source: "event", hits: 0,
                added: added, category: category
            ))
            seen.insert(zh)
        }

        for (en, value) in eventEn2zh {
            let (zh, category, added) = parseEventEntry(value)
            guard !zh.isEmpty, !seen.contains(zh) else { continue }
            list.append(GlossaryEntry(
                id: "en:\(en)", zh: zh, en: en,
                source: "event", hits: 0,
                added: added, category: category
            ))
        }

        list.sort { $0.hits > $1.hits || ($0.hits == $1.hits && $0.zh < $1.zh) }
        entries = list
    }

    private func readEventGlossaryFile() -> [String: Any] {
        eventExpiresAt = nil
        guard let data = FileManager.default.contents(atPath: eventGlossaryPath),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        if let expiry = obj["expires_at_epoch"] as? Double {
            guard expiry > Date().timeIntervalSince1970 else { return [:] }
            eventExpiresAt = expiry
        }
        return obj
    }

    private func parseEventEntry(_ value: Any) -> (String, String, String) {
        if let dict = value as? [String: Any] {
            return (
                dict["translation"] as? String ?? "",
                dict["category"] as? String ?? "",
                dict["added"] as? String ?? ""
            )
        }
        if let str = value as? String { return (str, "", "") }
        return ("", "", "")
    }

    private func loadControl() {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: controlPath)),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            if isPaused { isPaused = false }
            return
        }
        let paused = obj["paused"] as? Bool ?? false
        if isPaused != paused { isPaused = paused }
    }

    private func writeControl() {
        let obj: [String: Any] = ["paused": isPaused]
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: .prettyPrinted) else { return }
        try? data.write(to: URL(fileURLWithPath: controlPath), options: .atomic)
    }

    private func loadChanges(all: Bool) {
        guard let data = try? String(contentsOfFile: changesPath, encoding: .utf8) else { return }
        let lines = data.split(separator: "\n")
        let readFrom = all ? 0 : max(0, changes.count)
        var new: [GlossaryChange] = []

        for line in lines.dropFirst(readFrom) {
            guard let d = line.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { continue }
            let ts = obj["ts"] as? String ?? ""
            let added = obj["added"] as? [String: String] ?? [:]
            let removed = obj["removed"] as? [String] ?? []
            new.append(GlossaryChange(ts: ts, added: added, removed: removed))
        }

        if all {
            changes = new
        } else {
            changes.append(contentsOf: new)
        }
        if changes.count > 50 {
            changes = Array(changes.suffix(50))
        }
    }

    // MARK: - File helpers

    private func readGlossaryFile() -> [String: Any]? {
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: glossaryPath))
            guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  obj["zh2en"] == nil || obj["zh2en"] is [String: String],
                  obj["en2zh"] == nil || obj["en2zh"] is [String: String],
                  obj["_meta"] == nil || obj["_meta"] is [String: [String: Any]] else { return nil }
            return obj
        } catch CocoaError.fileReadNoSuchFile {
            return [:]
        } catch {
            return nil
        }
    }

    private func writeGlossaryFile(_ dict: [String: Any]) -> Bool {
        do {
            let data = try JSONSerialization.data(withJSONObject: dict, options: [.prettyPrinted, .sortedKeys])
            try data.write(to: URL(fileURLWithPath: glossaryPath), options: .atomic)
            loadGlossary()
            return true
        } catch {
            return false
        }
    }

    private func fileMtime(_ path: String) -> TimeInterval? {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: path),
              let date = attrs[.modificationDate] as? Date else { return nil }
        return date.timeIntervalSince1970
    }

    private func fileSize(_ path: String) -> UInt64? {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: path) else { return nil }
        return attrs[.size] as? UInt64
    }

    static func nowStr() -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ss"
        return f.string(from: Date())
    }
}
