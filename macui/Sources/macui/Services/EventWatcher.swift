import Foundation

/// 启动时跳过旧字幕。文件晚于监听器创建、被替换或截短时从头读。
@MainActor
final class EventWatcher {
    private let path: String
    private let onEvent: @MainActor (TranslationEvent) -> Void
    private var reader: EventReader?

    init(path: String, onEvent: @escaping @MainActor (TranslationEvent) -> Void) {
        self.path = path
        self.onEvent = onEvent
    }

    func start() {
        guard reader == nil else { return }
        let reader = EventReader(path: path) { [weak self] sender, events in
            guard let self, self.reader === sender else { return }
            for event in events { self.onEvent(event) }
        }
        self.reader = reader
        // 同步定位文件尾，返回后 launcher 就可以写启动消息。
        reader.start()
    }

    func stop() {
        reader = nil
    }
}

/// 文件状态只在专用串行队列中访问，每批按原顺序交给主线程。
private final class EventReader: @unchecked Sendable {
    private let path: String
    private let deliver: @MainActor (EventReader, [TranslationEvent]) -> Void
    private let queue = DispatchQueue(label: "whicc.events", qos: .userInitiated)
    private var source: DispatchSourceFileSystemObject?
    private var lines = EventLines()

    init(path: String, deliver: @escaping @MainActor (EventReader, [TranslationEvent]) -> Void) {
        self.path = path
        self.deliver = deliver
    }

    deinit { source?.cancel() }

    func start() {
        queue.sync { watch(skipHistory: true) }
    }

    private func watch(skipHistory: Bool) {
        source?.cancel()
        source = nil
        lines = EventLines()
        guard let file = FileHandle(forReadingAtPath: path) else {
            queue.asyncAfter(deadline: .now() + 0.25) { [weak self] in
                self?.watch(skipHistory: false)
            }
            return
        }
        if skipHistory { _ = try? file.seekToEnd() }
        let src = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: file.fileDescriptor,
            eventMask: [.write, .extend, .rename, .delete, .revoke], queue: queue
        )
        src.setEventHandler { [weak self, weak src] in
            guard let self, let src, !src.isCancelled else { return }
            if !src.data.isDisjoint(with: [.rename, .delete, .revoke]) {
                self.watch(skipHistory: false)
            } else {
                self.read(file)
            }
        }
        // 每个监听器只关闭自己的文件，避免快速重启时误关新句柄。
        src.setCancelHandler { try? file.close() }
        source = src
        src.resume()
        read(file)
    }

    private func read(_ file: FileHandle) {
        do {
            var info = stat()
            guard fstat(file.fileDescriptor, &info) == 0 else { return }
            if try file.offset() > UInt64(info.st_size) {
                try file.seek(toOffset: 0)
                lines = EventLines()
            }
            while let chunk = try file.read(upToCount: 64 * 1024), !chunk.isEmpty {
                let events = lines.decode(chunk)
                if !events.isEmpty {
                    DispatchQueue.main.async { [weak self] in
                        guard let self else { return }
                        self.deliver(self, events)
                    }
                }
            }
        } catch {
            fputs("[macui] 读取事件失败: \(error)\n", stderr)
        }
    }
}

/// 分块时保留半行的原始字节，超过上限只丢这一行，后续事件照常解析。
struct EventLines {
    private let decoder = JSONDecoder()
    private var line = Data()
    private var skipping = false

    mutating func decode(_ chunk: Data) -> [TranslationEvent] {
        var events: [TranslationEvent] = []
        var start = chunk.startIndex
        while start < chunk.endIndex {
            let end = chunk[start...].firstIndex(of: 0x0A) ?? chunk.endIndex
            if line.count + (end - start) > 1_000_000 {
                skipping = true
                line.removeAll()
            }
            if !skipping { line.append(chunk[start..<end]) }
            guard end < chunk.endIndex else { break }
            if !line.isEmpty, let event = try? decoder.decode(TranslationEvent.self, from: line) {
                events.append(event)
            }
            skipping = false
            line.removeAll(keepingCapacity: true)
            start = end + 1
        }
        return events
    }
}
