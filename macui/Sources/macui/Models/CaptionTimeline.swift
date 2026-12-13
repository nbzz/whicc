import Foundation
import Observation

/// 两个事件文件共享同一个句子编号。原文、流式译文和最终译文都更新这一行。
@Observable @MainActor
final class CaptionTimeline {
    let maxHistory = 80
    private(set) var rows: [OverlayCaption] = []
    private var oldestRemoved: UInt64 = 0
    // 淘汰旧译文时延续三句一段的分组，避免整篇重新换行。
    private(set) var articleOffset = 0
    @ObservationIgnored private var discarded: [String] = []

    // 译文走另一个文件，撤回原文后仍可能收到它的翻译。
    func discard(_ key: String?) {
        guard let key, Self.sequence(key) != nil, !discarded.contains(key) else { return }
        rows.removeAll { $0.id == key && !$0.isFinal }
        discarded.append(key)
        if discarded.count > maxHistory { discarded.removeFirst() }
    }

    /// 后一句只有原文时，先保留上一句译文。积压多句时只展示最近两句。
    private var focusIndex: Int? {
        guard let last = rows.indices.last else { return nil }
        let newest = rows[last]
        if last > 0, !newest.isFinal, newest.translatedText.isEmpty {
            let previous = rows[last - 1]
            if !previous.isFinal || !previous.translatedText.isEmpty { return last - 1 }
        }
        return last
    }

    var current: OverlayCaption? { focusIndex.map { rows[$0] } }

    var preview: OverlayCaption? {
        guard let i = focusIndex, i + 1 < rows.count else { return nil }
        return rows.last
    }

    var archive: [OverlayCaption] {
        guard let i = focusIndex else { return [] }
        return rows.prefix(i).filter { $0.isFinal || $0.sourceConfirmed }
    }

    /// 复制只取已定稿的句子，与屏幕当前能放下多少行无关。
    var finalized: [OverlayCaption] { rows.filter(\.isFinal) }

    func receive(_ event: TranslationEvent, sourceOnly: Bool = false) {
        if let key = event.sourceKey, discarded.contains(key) { return }
        let sourceEvent = event.isPartial || event.isFinal
        let source = (sourceEvent ? event.text : event.sourceText ?? event.deltaSourceText) ?? ""
        let translated = event.translatedFullText ?? event.translatedDeltaText ?? ""
        let final = event.isTranslationFinal || (sourceOnly && event.isFinal)
        guard !source.isEmpty || !translated.isEmpty || event.isTranslationPartial else { return }

        // 兼容旧格式。旧的草稿事件逐条编号，不能把每个 token 当作新句子。
        let sequence = event.sourceKey.flatMap(Self.sequence)
        let id = sequence != nil || final ? event.sourceKey ?? UUID().uuidString : "legacy-draft"
        if let sequence, sequence <= oldestRemoved { return }
        if final && sequence == nil && rows.last?.id == "legacy-draft" { rows.removeLast() }

        let index = rows.lastIndex { $0.id == id }
        if let index, rows[index].isFinal && event.eventType != "translation_reset" { return }
        if index == nil, !final, let sequence, let last = rows.last?.sequence, sequence < last { return }
        var row = index.map { rows[$0] } ?? OverlayCaption(
            id: id, sourceText: "", translatedText: "", mode: "partial", translateMs: 0,
            sequence: sequence, isFinal: false
        )

        if final {
            if !source.isEmpty { row.sourceText = source }
            row.translatedText = translated
            row.sourceConfirmed = true
            row.isFinal = true
            row.stableTranslation = ""
            row.mode = event.sourceUpdateMode ?? "final"
            row.translateMs = event.translateMs ?? 0
        } else if sourceEvent {
            guard !row.sourceConfirmed else { return }
            row.sourceText = source
            row.sourceConfirmed = event.isFinal
        } else {
            // 翻译端看到的原文可能已落后几帧，不能用它回退实时原文。
            if row.sourceText.isEmpty { row.sourceText = source }
            if translated.isEmpty && row.translatedText.isEmpty { return }
            row.translatedText = translated
            let prefix = event.stableTranslatedPrefix ?? ""
            row.stableTranslation = translated.hasPrefix(prefix) ? prefix : ""
        }

        if let index {
            if rows[index] != row { rows[index] = row }
        } else if let sequence, let next = rows.firstIndex(where: { ($0.sequence ?? 0) > sequence }) {
            rows.insert(row, at: next)
        } else {
            rows.append(row)
        }
        let limit = maxHistory + 1 + (preview == nil ? 0 : 1)
        while rows.count > limit {
            let removed = rows.removeFirst()
            if let sequence = removed.sequence { oldestRemoved = max(oldestRemoved, sequence) }
            if !removed.translatedText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                articleOffset = (articleOffset + 1) % TranslationParagraph.sentencesPerParagraph
            }
        }
    }

    private static func sequence(_ key: String) -> UInt64? {
        guard key.hasPrefix("asr-") else { return nil }
        return UInt64(key.dropFirst(4))
    }
}
