import Charts
import SwiftUI

/// The sound tracing graph. Height = how far the sound rose above the learned
/// sound-machine baseline. Coloured bands are detected sounds, dots mark alerts,
/// thin strips along the top are tags people made.
///
/// Pinch to zoom (one minute to a full day), drag to move through time, tap a
/// sound to pick it, press and hold then drag to mark a stretch.
struct TimelineChart: View {
    let timeline: Timeline
    /// The stretch of time on screen. Pinching and dragging change it.
    @Binding var range: ClosedRange<Date>
    @Binding var selection: ClosedRange<Date>?
    /// Called when a pinch or drag ends, so the owner can fetch data for the new window.
    var settled: () -> Void = {}

    static let minSpan: TimeInterval = 60
    static let maxSpan: TimeInterval = 24 * 3600

    @State private var base: ClosedRange<Date>?      // the window when the current gesture began
    @State private var pinching = false
    @State private var marking = false               // press-and-hold selection in progress
    @State private var markStart: Date?

    private var span: TimeInterval { range.upperBound.timeIntervalSince(range.lowerBound) }

    /// Only what is on screen (plus a little) is drawn; the timeline holds more.
    private var points: [TracePoint] {
        let lo = range.lowerBound.addingTimeInterval(-span * 0.05), hi = range.upperBound.addingTimeInterval(span * 0.05)
        return timeline.points.filter { $0.date >= lo && $0.date <= hi }
    }
    private var events: [SoundEvent] {
        timeline.events.filter { $0.end >= range.lowerBound && $0.start <= range.upperBound }
    }
    private var labels: [SoundLabel] {
        timeline.labels.filter { $0.end >= range.lowerBound && $0.start <= range.upperBound }
    }

    private var axisFormat: Date.FormatStyle {
        if span <= 5 * 60 { return .dateTime.hour().minute().second() }
        if span <= 6 * 3600 { return .dateTime.hour().minute() }
        return .dateTime.hour()
    }

    private var yMax: Double {
        max(15, (points.map(\.novelty).max() ?? 0) * 1.15)
    }

    var body: some View {
        Chart {
            ForEach(events) { ev in
                RectangleMark(xStart: .value("Start", clamp(ev.start)),
                              xEnd: .value("End", clamp(max(ev.end, ev.start.addingTimeInterval(minWidth)))),
                              yStart: .value("Low", 0), yEnd: .value("High", yMax))
                    .foregroundStyle(SoundClass.color(ev.cls).opacity(ev.wouldAlert ? 0.32 : 0.2))
            }
            ForEach(labels) { lab in
                RectangleMark(xStart: .value("Start", clamp(lab.start)),
                              xEnd: .value("End", clamp(max(lab.end, lab.start.addingTimeInterval(minWidth)))),
                              yStart: .value("Low", yMax * 0.95), yEnd: .value("High", yMax))
                    .foregroundStyle(SoundClass.color(lab.cls))
            }
            ForEach(points) { p in
                AreaMark(x: .value("Time", p.date), y: .value("Above baseline", min(p.novelty, yMax)))
                    .foregroundStyle(Theme.teal.opacity(0.3))
                    .interpolationMethod(.stepCenter)
            }
            ForEach(events.filter(\.alerted)) { ev in
                PointMark(x: .value("Alert", clamp(ev.start.addingTimeInterval(ev.duration / 2))),
                          y: .value("Top", yMax * 0.88))
                    .foregroundStyle(Theme.alertLine)
                    .symbolSize(60)
            }
            if let selection {
                RectangleMark(xStart: .value("Start", selection.lowerBound),
                              xEnd: .value("End", selection.upperBound),
                              yStart: .value("Low", 0), yEnd: .value("High", yMax))
                    .foregroundStyle(Theme.yellow.opacity(0.22))
                RuleMark(x: .value("Start", selection.lowerBound))
                    .foregroundStyle(Theme.yellow).lineStyle(StrokeStyle(lineWidth: 2))
                RuleMark(x: .value("End", selection.upperBound))
                    .foregroundStyle(Theme.yellow).lineStyle(StrokeStyle(lineWidth: 2))
            }
        }
        .chartXScale(domain: range)
        .chartYScale(domain: 0...yMax)
        .chartXAxis {
            AxisMarks(values: .automatic(desiredCount: 4)) { _ in
                AxisGridLine().foregroundStyle(Theme.line)
                AxisValueLabel(format: axisFormat).foregroundStyle(Theme.muted)
            }
        }
        .chartYAxis {
            AxisMarks(position: .leading, values: .automatic(desiredCount: 3)) { value in
                AxisGridLine().foregroundStyle(Theme.line)
                AxisValueLabel {
                    if let v = value.as(Double.self) {
                        Text("+\(Int(v)) dB").font(.caption2).foregroundStyle(Theme.muted)
                    }
                }
            }
        }
        .chartOverlay { proxy in
            GeometryReader { geo in
                let width = max(1, proxy.plotSize.width)
                Rectangle().fill(.clear).contentShape(Rectangle())
                    // Press and hold, then drag: mark a stretch to play or tag.
                    .gesture(
                        LongPressGesture(minimumDuration: 0.35)
                            .sequenced(before: DragGesture(minimumDistance: 0))
                            .onChanged { value in
                                guard case .second(true, let drag) = value else { return }
                                marking = true
                                guard let drag, let now = date(at: drag.location, proxy: proxy, geo: geo) else { return }
                                if markStart == nil { markStart = date(at: drag.startLocation, proxy: proxy, geo: geo) ?? now }
                                if let start = markStart { selection = min(start, now)...max(start, now) }
                            }
                            .onEnded { _ in
                                marking = false
                                markStart = nil
                            }
                    )
                    // One finger drag: move through time.
                    .simultaneousGesture(
                        DragGesture(minimumDistance: 10)
                            .onChanged { g in
                                guard !marking, !pinching, abs(g.translation.width) > abs(g.translation.height) else { return }
                                if base == nil { base = range }
                                guard let base else { return }
                                let baseSpan = base.upperBound.timeIntervalSince(base.lowerBound)
                                range = Self.window(lower: base.lowerBound.addingTimeInterval(-Double(g.translation.width / width) * baseSpan),
                                                    span: baseSpan)
                            }
                            .onEnded { _ in
                                guard !marking, !pinching else { return }
                                if base != nil { base = nil; settled() }
                            }
                    )
                    // Two fingers: zoom around the point between them.
                    .simultaneousGesture(
                        MagnifyGesture()
                            .onChanged { v in
                                if !pinching { pinching = true; base = range }
                                guard let base else { return }
                                let baseSpan = base.upperBound.timeIntervalSince(base.lowerBound)
                                let newSpan = min(Self.maxSpan, max(Self.minSpan, baseSpan / Double(max(0.05, v.magnification))))
                                let anchor = Double(min(1, max(0, v.startAnchor.x)))
                                let pivot = base.lowerBound.addingTimeInterval(anchor * baseSpan)
                                range = Self.window(lower: pivot.addingTimeInterval(-anchor * newSpan), span: newSpan)
                            }
                            .onEnded { _ in
                                pinching = false
                                base = nil
                                settled()
                            }
                    )
                    // Tap: pick the sound under the finger.
                    .simultaneousGesture(
                        SpatialTapGesture()
                            .onEnded { v in
                                guard !marking, let at = date(at: v.location, proxy: proxy, geo: geo) else { return }
                                selection = tapSelection(at)
                            }
                    )
            }
        }
    }

    /// A window of `span` starting at `lower`, never running past the present.
    static func window(lower: Date, span: TimeInterval) -> ClosedRange<Date> {
        let now = Date()
        let upper = min(lower.addingTimeInterval(span), now)
        return upper.addingTimeInterval(-span)...upper
    }

    /// Thin events still need to be visible on a long timeline.
    private var minWidth: TimeInterval {
        range.upperBound.timeIntervalSince(range.lowerBound) / 300
    }

    private func clamp(_ d: Date) -> Date { min(max(d, range.lowerBound), range.upperBound) }

    private func date(at point: CGPoint, proxy: ChartProxy, geo: GeometryProxy) -> Date? {
        guard let anchor = proxy.plotFrame else { return nil }
        let x = point.x - geo[anchor].origin.x
        guard let d = proxy.value(atX: x, as: Date.self) else { return nil }
        return clamp(d)
    }

    /// A tap selects the detected sound under the finger, or a short span around it.
    private func tapSelection(_ at: Date) -> ClosedRange<Date> {
        let slop = minWidth * 2
        if let ev = events.first(where: {
            $0.start.addingTimeInterval(-slop) <= at && at <= $0.end.addingTimeInterval(slop)
        }) {
            return ev.start...max(ev.end, ev.start.addingTimeInterval(1))
        }
        let half = max(5, minWidth * 3)
        return clamp(at.addingTimeInterval(-half))...clamp(at.addingTimeInterval(half))
    }
}
