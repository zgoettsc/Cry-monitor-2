import Charts
import SwiftUI

/// The sound tracing graph. Height = how far the sound rose above the learned
/// sound-machine baseline. Coloured bands are detected sounds, dots mark alerts,
/// thin strips along the top are tags people made. Tap to pick a moment, drag
/// to highlight a span.
struct TimelineChart: View {
    let timeline: Timeline
    let range: ClosedRange<Date>
    @Binding var selection: ClosedRange<Date>?

    @State private var dragStart: Date?

    private var yMax: Double {
        max(15, (timeline.points.map(\.novelty).max() ?? 0) * 1.15)
    }

    var body: some View {
        Chart {
            ForEach(timeline.events) { ev in
                RectangleMark(xStart: .value("Start", clamp(ev.start)),
                              xEnd: .value("End", clamp(max(ev.end, ev.start.addingTimeInterval(minWidth)))),
                              yStart: .value("Low", 0), yEnd: .value("High", yMax))
                    .foregroundStyle(SoundClass.color(ev.cls).opacity(ev.wouldAlert ? 0.32 : 0.2))
            }
            ForEach(timeline.labels) { lab in
                RectangleMark(xStart: .value("Start", clamp(lab.start)),
                              xEnd: .value("End", clamp(max(lab.end, lab.start.addingTimeInterval(minWidth)))),
                              yStart: .value("Low", yMax * 0.95), yEnd: .value("High", yMax))
                    .foregroundStyle(SoundClass.color(lab.cls))
            }
            ForEach(timeline.points) { p in
                AreaMark(x: .value("Time", p.date), y: .value("Above baseline", min(p.novelty, yMax)))
                    .foregroundStyle(Theme.teal.opacity(0.3))
                    .interpolationMethod(.stepCenter)
            }
            ForEach(timeline.events.filter(\.alerted)) { ev in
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
            AxisMarks(values: .automatic(desiredCount: 5)) { _ in
                AxisGridLine().foregroundStyle(Theme.line)
                AxisValueLabel(format: .dateTime.hour()).foregroundStyle(Theme.muted)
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
                Rectangle().fill(.clear).contentShape(Rectangle())
                    .gesture(
                        DragGesture(minimumDistance: 0)
                            .onChanged { g in
                                guard let now = date(at: g.location, proxy: proxy, geo: geo) else { return }
                                if dragStart == nil { dragStart = date(at: g.startLocation, proxy: proxy, geo: geo) ?? now }
                                guard let start = dragStart else { return }
                                if abs(g.translation.width) > 6 {
                                    selection = min(start, now)...max(start, now)
                                }
                            }
                            .onEnded { g in
                                defer { dragStart = nil }
                                guard abs(g.translation.width) <= 6,
                                      let at = date(at: g.location, proxy: proxy, geo: geo) else { return }
                                selection = tapSelection(at)
                            }
                    )
            }
        }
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
        if let ev = timeline.events.first(where: {
            $0.start.addingTimeInterval(-slop) <= at && at <= $0.end.addingTimeInterval(slop)
        }) {
            return ev.start...max(ev.end, ev.start.addingTimeInterval(1))
        }
        let half = max(5, minWidth * 3)
        return clamp(at.addingTimeInterval(-half))...clamp(at.addingTimeInterval(half))
    }
}
