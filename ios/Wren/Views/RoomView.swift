import SwiftUI

/// One room: status, the sound graph with tagging, and what was heard.
struct RoomView: View {
    let roomID: Int
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var audio = AudioService.shared

    /// The stretch of time on the graph. Pinch, drag or the buttons change it.
    @State private var range: ClosedRange<Date> = Date().addingTimeInterval(-3 * 3600)...Date()
    @State private var loadKey = 0                   // bumped when the window settles, to fetch its data
    @State private var timeline: Timeline?
    @State private var selection: ClosedRange<Date>?
    @State private var tagging = false
    @State private var listening = false
    @State private var loading = false
    @State private var playingID: Int?               // the sound whose clip is playing
    @State private var playingGroup: Int?            // ...or the group of sounds playing as one stretch
    @State private var openGroups: Set<Int> = []     // groups unfolded to show their parts
    @State private var askClear = false
    @State private var showQuiet = false             // also list sounds under the room's "hide below" level

    private var room: Room? { state.rooms.first { $0.id == roomID } }
    private var span: TimeInterval { range.upperBound.timeIntervalSince(range.lowerBound) }
    /// The window ends at the present (within a few seconds), so it should keep up with it.
    private var followNow: Bool { Date().timeIntervalSince(range.upperBound) < max(5, span * 0.02) }

    var body: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                if let room {
                    VStack(alignment: .leading, spacing: 10) {
                        titleRow(room)
                        rangePicker
                        chartCard
                        if let selection { selectionBar(selection) }
                        Text("Pinch to zoom, drag to move through time. Tap a sound to pick it, or press and hold, then drag, to mark any stretch.")
                            .font(.system(size: 13)).foregroundStyle(Theme.muted).padding(.horizontal, 6)
                        if room.unreviewed > 0 {
                            NavigationLink {
                                ReviewView(room: room)
                            } label: {
                                HStack {
                                    Text("Review \(room.unreviewed) sound\(room.unreviewed == 1 ? "" : "s")")
                                    Spacer()
                                    Image(systemName: "chevron.right").font(.system(size: 15, weight: .bold))
                                }
                                .padding(.horizontal, 20)
                            }
                            .buttonStyle(PillStyle())
                            .padding(.top, 4)
                            Button("Skip everything older than a day") { askClear = true }
                                .font(.system(size: 14, weight: .semibold)).foregroundStyle(Theme.teal)
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                        heardList
                    }
                    .padding(.horizontal, 16)
                    .padding(.bottom, 24)
                } else {
                    Text("Room not found").foregroundStyle(Theme.muted).padding(40)
                }
            }
            .refreshable { await reload() }
        }
        .background(Theme.bg.ignoresSafeArea())
        .toolbar(.hidden, for: .navigationBar)
        .task(id: loadKey) { await load() }
        .sheet(isPresented: $tagging) {
            if let selection {
                TagSheet(roomID: roomID, range: selection, guess: guess(for: selection)) { await reload() }
                    .presentationDetents([.large])
            }
        }
        .fullScreenCover(isPresented: $listening) { ListenView(roomID: roomID) }
        .onDisappear { audio.stopClip() }
        .confirmationDialog("Stop asking about sounds older than a day?", isPresented: $askClear,
                            titleVisibility: .visible) {
            Button("Skip them") { clearBacklog() }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Nothing is deleted. They stay in the list and can still be played and tagged.")
        }
    }

    private var header: some View {
        HStack(spacing: 8) {
            CircleButton(systemImage: "chevron.left", label: "Back") { dismiss() }
            Spacer()
            Button { listening = true } label: {
                Label("Listen", systemImage: "speaker.wave.2.fill")
                    .font(.system(size: 15, weight: .bold))
                    .foregroundStyle(Theme.bg)
                    .padding(.horizontal, 16)
                    .frame(height: 44)
                    .background(Theme.text, in: Capsule())
            }
            if let room {
                NavigationLink { RoomSettingsView(room: room) } label: {
                    Image(systemName: "slider.horizontal.3")
                        .font(.system(size: 17, weight: .semibold))
                        .foregroundStyle(Theme.text)
                        .frame(width: 44, height: 44)
                        .background(Theme.raised, in: Circle())
                }
                .accessibilityLabel("Alert settings")
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 8)
    }

    private func titleRow(_ room: Room) -> some View {
        HStack(alignment: .lastTextBaseline) {
            Text(room.name).font(.system(size: 36, weight: .bold)).kerning(-0.8).foregroundStyle(Theme.text)
                .lineLimit(1).minimumScaleFactor(0.6)
            Spacer()
            if room.nodes.isEmpty {
                StatusBadge(text: "NO MONITOR", color: Theme.dim)
            } else if !room.online {
                StatusBadge(text: "OFFLINE", color: Theme.dim)
            } else if let a = room.active {
                StatusBadge(text: SoundClass.gerund(a.cls).uppercased(), color: SoundClass.color(a.cls))
            } else {
                StatusBadge(text: room.shadowMode ? "LEARNING" : "QUIET NOW", color: room.shadowMode ? Theme.amber : Theme.green)
            }
        }
        .padding(.horizontal, 6)
        .padding(.top, 10)
    }

    private var rangePicker: some View {
        HStack(spacing: 4) {
            ForEach([300.0, 3600.0, 21600.0, 86400.0], id: \.self) { (seconds: Double) in
                let title = seconds < 3600 ? "\(Int(seconds / 60)) min" : "\(Int(seconds / 3600)) h"
                let on = abs(span - seconds) < seconds * 0.02
                Button {
                    // Keep the same right-hand edge, change how much time is shown.
                    range = TimelineChart.window(lower: range.upperBound.addingTimeInterval(-seconds), span: seconds)
                    selection = nil
                    loadKey += 1
                } label: {
                    Text(title)
                        .font(.system(size: 14, weight: on ? .bold : .semibold))
                        .foregroundStyle(on ? Theme.text : Theme.muted)
                        .frame(maxWidth: .infinity, minHeight: 36)
                        .background(on ? Theme.pressed : Color.clear, in: RoundedRectangle(cornerRadius: 10))
                }
            }
        }
        .padding(4)
        .background(Theme.card, in: RoundedRectangle(cornerRadius: 14))
    }

    private var chartCard: some View {
        VStack(spacing: 8) {
            if let timeline {
                TimelineChart(timeline: timeline, range: $range, selection: $selection) { loadKey += 1 }
                    .frame(height: 190)
            } else {
                ProgressView().tint(Theme.teal).frame(maxWidth: .infinity, minHeight: 190)
            }
            HStack {
                Button { page(-1) } label: { Image(systemName: "chevron.left").frame(width: 44, height: 32) }
                Spacer()
                Text(rangeTitle).font(.system(size: 13)).foregroundStyle(Theme.muted)
                Spacer()
                Button { page(1) } label: { Image(systemName: "chevron.right").frame(width: 44, height: 32) }
                    .disabled(followNow)
                    .opacity(followNow ? 0.3 : 1)
            }
            .foregroundStyle(Theme.text)
        }
        .padding(.horizontal, 12)
        .padding(.top, 14)
        .padding(.bottom, 6)
        .background(Theme.card, in: RoundedRectangle(cornerRadius: 20))
    }

    private func selectionBar(_ sel: ClosedRange<Date>) -> some View {
        let seconds = sel.upperBound.timeIntervalSince(sel.lowerBound)
        return HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 1) {
                Text(sel.lowerBound.formatted(date: .omitted, time: .standard).lowercased())
                    .font(.system(size: 16, weight: .bold)).monospacedDigit().foregroundStyle(Theme.text)
                Text("\(TimeText.duration(seconds)) selected")
                    .font(.system(size: 13)).foregroundStyle(Color(hex: 0xE6D9A8))
            }
            Spacer()
            Button {
                Task {
                    if audio.isPlayingClip { audio.stopClip(); return }
                    playingID = nil
                    await state.run {
                        let start = sel.lowerBound.timeIntervalSince1970
                        try await audio.playClip(room: roomID, start: start,
                                                 end: min(sel.upperBound.timeIntervalSince1970, start + 170))
                    }
                }
            } label: {
                Label(audio.isPlayingClip ? "Stop" : "Play", systemImage: audio.isPlayingClip ? "stop.fill" : "play.fill")
                    .font(.system(size: 15, weight: .semibold)).foregroundStyle(Color(hex: 0xFFF3C4))
                    .padding(.horizontal, 16).frame(height: 44)
                    .background(Color(hex: 0x4A3F17), in: Capsule())
            }
            Button { tagging = true } label: {
                Label("Tag", systemImage: "tag.fill")
                    .font(.system(size: 15, weight: .bold)).foregroundStyle(Theme.selectionBg)
                    .padding(.horizontal, 18).frame(height: 44)
                    .background(Theme.yellow, in: Capsule())
            }
            .disabled(seconds > 600)
            .opacity(seconds > 600 ? 0.4 : 1)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(Theme.selectionBg, in: RoundedRectangle(cornerRadius: 20))
        .overlay(RoundedRectangle(cornerRadius: 20).stroke(Theme.yellow, lineWidth: 1.5))
    }

    /// The sounds in the window on screen, newest first.
    private var eventsInWindow: [SoundEvent] {
        (timeline?.events ?? []).filter { $0.end >= range.lowerBound && $0.start <= range.upperBound }
    }

    private var quietCount: Int { eventsInWindow.filter { $0.quiet == true }.count }

    private var shownEvents: [SoundEvent] {
        eventsInWindow
            .filter { showQuiet || $0.quiet != true }
            .reversed()
            .prefix(200)
            .map { $0 }
    }

    /// Untagged sounds that matter most: anything that alerted or would have,
    /// was flagged, or was guessed as crying, screaming or calling out.
    private var firstEvents: [SoundEvent] {
        shownEvents.filter(\.needsEarFirst).sorted {
            let a = $0.wouldAlert || $0.alerted, b = $1.wouldAlert || $1.alerted
            return a != b ? a : $0.startTs > $1.startTs
        }
    }

    @ViewBuilder private var heardList: some View {
        let first = firstEvents
        if !first.isEmpty {
            SectionLabel(text: "CHECK THESE FIRST").padding(.top, 10)
            LazyVStack(spacing: 0) {
                ForEach(Array(first.enumerated()), id: \.element.id) { index, ev in
                    row(ev)
                    if index < first.count - 1 { Rectangle().fill(Theme.line).frame(height: 1) }
                }
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 4)
            .background(Theme.card, in: RoundedRectangle(cornerRadius: 20))
        }
        let groups = SoundGroup.make(shownEvents.filter { !$0.needsEarFirst })
        if !groups.isEmpty {
            SectionLabel(text: first.isEmpty ? "HEARD IN THIS SPAN" : "EVERYTHING ELSE IN THIS SPAN").padding(.top, 10)
            LazyVStack(spacing: 0) {
                ForEach(Array(groups.enumerated()), id: \.element.id) { index, group in
                    if group.events.count == 1, let ev = group.events.first {
                        row(ev)
                    } else {
                        GroupRow(group: group,
                                 open: openGroups.contains(group.id),
                                 playing: audio.isPlayingClip && playingGroup == group.id,
                                 toggle: {
                                     if openGroups.contains(group.id) { openGroups.remove(group.id) }
                                     else { openGroups.insert(group.id) }
                                 },
                                 play: { play(group) },
                                 confirm: { answer(group.pending.map(\.id)) },
                                 tag: {
                                     selection = group.start...group.end
                                     tagging = true
                                 })
                        if openGroups.contains(group.id) {
                            ForEach(group.events) { ev in
                                row(ev).padding(.leading, 14)
                            }
                        }
                    }
                    if index < groups.count - 1 { Rectangle().fill(Theme.line).frame(height: 1) }
                }
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 4)
            .background(Theme.card, in: RoundedRectangle(cornerRadius: 20))
        }
        if quietCount > 0 {
            Button(showQuiet ? "Hide \(quietCount) quiet sound\(quietCount == 1 ? "" : "s")"
                             : "Show \(quietCount) quiet sound\(quietCount == 1 ? "" : "s")") {
                showQuiet.toggle()
            }
            .font(.system(size: 14, weight: .semibold)).foregroundStyle(Theme.teal)
            .frame(maxWidth: .infinity, minHeight: 44)
        }
    }

    private func row(_ ev: SoundEvent) -> some View {
        EventRow(event: ev,
                 playing: audio.isPlayingClip && playingID == ev.id,
                 select: { selection = eventSpan(ev) },
                 play: { play(ev) },
                 confirm: { answer([ev.id]) },
                 tag: {
                     selection = eventSpan(ev)
                     tagging = true
                 },
                 reset: { reset(ev) })
    }

    /// Play a whole group of sounds as one stretch, pauses included.
    private func play(_ group: SoundGroup) {
        if audio.isPlayingClip && playingGroup == group.id {
            audio.stopClip()
            playingGroup = nil
            return
        }
        audio.stopClip()
        playingID = nil
        playingGroup = group.id
        selection = group.start...group.end
        Task {
            await state.run {
                let start = group.start.timeIntervalSince1970 - 1
                try await audio.playClip(room: roomID, start: start,
                                         end: min(group.end.timeIntervalSince1970 + 1, start + 170))
            }
        }
    }

    /// Confirm these sounds as what Wren guessed.
    private func answer(_ ids: [Int]) {
        guard !ids.isEmpty else { return }
        Task {
            await state.run {
                let _: AnswerManyResponse = try await HubClient.shared.call(
                    "POST", "rooms/\(roomID)/events/answer", body: ["ids": ids])
            }
            await reload()
        }
    }

    private func clearBacklog() {
        Task {
            await state.run {
                let _: ReviewClearResponse = try await HubClient.shared.call(
                    "POST", "rooms/\(roomID)/review/clear", body: ["older_than_hours": 24])
            }
            await state.refresh()
        }
    }

    private func eventSpan(_ ev: SoundEvent) -> ClosedRange<Date> {
        ev.start...max(ev.end, ev.start.addingTimeInterval(1))
    }

    /// Play this sound from its own row, with a second of lead-in and lead-out.
    private func play(_ ev: SoundEvent) {
        if audio.isPlayingClip && playingID == ev.id {
            audio.stopClip()
            playingID = nil
            return
        }
        audio.stopClip()
        playingGroup = nil
        playingID = ev.id
        selection = eventSpan(ev)
        Task {
            await state.run {
                let start = ev.startTs - 1
                try await audio.playClip(room: roomID, start: start, end: min(ev.endTs + 1, start + 170))
            }
        }
    }

    /// Undo a tag so the sound can be played and tagged again.
    private func reset(_ ev: SoundEvent) {
        Task {
            await state.run {
                let _: SoundEvent = try await HubClient.shared.call("POST", "events/\(ev.id)/reset")
            }
            await reload()
        }
    }

    /// Wren's own class for the selected stretch, if it matches a detected sound.
    private func guess(for sel: ClosedRange<Date>) -> String? {
        timeline?.events.first { $0.start <= sel.upperBound && $0.end >= sel.lowerBound }?.cls
    }

    private var rangeTitle: String {
        let f = Date.FormatStyle(date: .abbreviated, time: .shortened)
        return "\(range.lowerBound.formatted(f)) – \(followNow ? "now" : range.upperBound.formatted(date: .omitted, time: .shortened))"
    }

    private func page(_ direction: Double) {
        range = TimelineChart.window(lower: range.lowerBound.addingTimeInterval(direction * span * 0.8), span: span)
        selection = nil
        loadKey += 1
    }

    private func reload() async {
        if followNow { range = TimelineChart.window(lower: Date().addingTimeInterval(-span), span: span) }
        await load()
        await state.refresh()
    }

    /// Fetch the window on screen plus most of a window either side, so a drag
    /// shows data straight away instead of a blank edge.
    private func load() async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        let pad = span * 0.9
        let start = range.lowerBound.addingTimeInterval(-pad)
        let end = min(range.upperBound.addingTimeInterval(pad), Date())
        await state.run {
            timeline = try await HubClient.shared.timeline(room: roomID, start: start, end: end, points: 1800)
        }
    }
}

/// One detected sound, with its own Play, Tag and Reset.
struct EventRow: View {
    let event: SoundEvent
    var playing = false
    var select: () -> Void = {}
    var play: (() -> Void)?
    var confirm: (() -> Void)?
    var tag: (() -> Void)?
    var reset: (() -> Void)?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            summary
                .contentShape(Rectangle())
                .onTapGesture(perform: select)
            if play != nil || tag != nil {
                HStack(spacing: 8) {
                    if let play {
                        RowButton(title: playing ? "Stop" : "Play", systemImage: playing ? "stop.fill" : "play.fill",
                                  fill: playing ? Theme.yellow : Theme.raised,
                                  foreground: playing ? Theme.selectionBg : Theme.text, action: play)
                    }
                    if event.reviewedCorrect == nil {
                        if let confirm {
                            RowButton(title: "Confirm", systemImage: "checkmark", fill: Theme.green,
                                      foreground: Color(hex: 0x052417), action: confirm)
                                .accessibilityLabel("Confirm it was \(SoundClass.title(event.cls).lowercased())")
                        }
                        if let tag {
                            RowButton(title: "Tag", systemImage: "tag.fill", fill: Theme.teal, foreground: Theme.bg, action: tag)
                        }
                    } else {
                        if let tag {
                            RowButton(title: "Change", systemImage: "tag", fill: Theme.raised, foreground: Theme.text, action: tag)
                        }
                        if let reset {
                            RowButton(title: "Reset", systemImage: "arrow.uturn.backward", fill: Theme.raised,
                                      foreground: Theme.soft, action: reset)
                        }
                    }
                    Spacer(minLength: 0)
                }
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 10)
        .background(playing ? Theme.selectionBg : Color.clear, in: RoundedRectangle(cornerRadius: 14))
        .overlay(RoundedRectangle(cornerRadius: 14).stroke(playing ? Theme.yellow : Color.clear, lineWidth: 1.5))
    }

    private var summary: some View {
        HStack(spacing: 12) {
            Circle().fill(SoundClass.color(event.shownCls)).frame(width: 12, height: 12)
            (Text(SoundClass.title(event.shownCls)).fontWeight(.semibold).foregroundColor(Theme.text)
             + Text(" · \(TimeText.duration(event.duration))").foregroundColor(Theme.muted))
                .font(.system(size: 16))
            Spacer()
            if event.alerted {
                Image(systemName: "bell.fill").font(.system(size: 13)).foregroundStyle(Theme.alertLine)
                    .accessibilityLabel("Alert sent")
            } else if event.wouldAlert {
                Image(systemName: "bell.slash").font(.system(size: 13)).foregroundStyle(Theme.amber)
                    .accessibilityLabel("Would have alerted")
            }
            if let ok = event.reviewedCorrect {
                Image(systemName: ok ? "checkmark.circle.fill" : "pencil.circle.fill")
                    .font(.system(size: 14)).foregroundStyle(ok ? Theme.green : Theme.teal)
                    .accessibilityLabel(ok ? "You confirmed this" : "You corrected this")
            }
            Text(TimeText.time(event.startTs)).font(.system(size: 14)).foregroundStyle(Theme.muted)
        }
        .frame(minHeight: 32)
    }
}

/// Sounds that came close together (a bedtime chat with pauses, a run of
/// coughs), shown as one row that can be answered once or unfolded.
struct SoundGroup: Identifiable {
    let events: [SoundEvent]                       // newest first
    var id: Int { events.last?.id ?? 0 }           // the oldest part: stays the same as newer parts join
    var start: Date { events.last?.start ?? .distantPast }
    var end: Date { events.map(\.end).max() ?? .distantPast }
    var soundSeconds: Double { events.reduce(0) { $0 + $1.duration } }
    var pending: [SoundEvent] { events.filter { $0.reviewedCorrect == nil } }

    /// The kind that fills most of the group, and whether there is more than one kind.
    var mainCls: String {
        var seconds: [String: Double] = [:]
        for ev in events { seconds[ev.shownCls, default: 0] += max(ev.duration, 0.1) }
        return seconds.max { $0.value < $1.value }?.key ?? "other"
    }
    var mixed: Bool { Set(events.map(\.shownCls)).count > 1 }

    /// Join sounds separated by less than `gap` seconds, as long as the whole
    /// stretch stays short enough to tag in one go.
    static func make(_ events: [SoundEvent], gap: Double = 30, maxSpan: Double = 570) -> [SoundGroup] {
        var out: [SoundGroup] = []
        var current: [SoundEvent] = []
        for ev in events {                         // newest first
            if let oldest = current.last, let newest = current.first,
               oldest.startTs - ev.endTs <= gap, newest.endTs - ev.startTs <= maxSpan {
                current.append(ev)
            } else {
                if !current.isEmpty { out.append(SoundGroup(events: current)) }
                current = [ev]
            }
        }
        if !current.isEmpty { out.append(SoundGroup(events: current)) }
        return out
    }
}

/// One row for a group of sounds: answer them all at once, or unfold to see each.
struct GroupRow: View {
    let group: SoundGroup
    var open = false
    var playing = false
    var toggle: () -> Void
    var play: () -> Void
    var confirm: () -> Void
    var tag: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Button(action: toggle) {
                HStack(spacing: 12) {
                    Circle().fill(SoundClass.color(group.mainCls)).frame(width: 12, height: 12)
                    VStack(alignment: .leading, spacing: 1) {
                        (Text(SoundClass.title(group.mainCls)).fontWeight(.semibold).foregroundColor(Theme.text)
                         + Text(" · \(group.events.count) sounds").foregroundColor(Theme.muted))
                            .font(.system(size: 16))
                        Text(detail).font(.system(size: 13)).foregroundStyle(Theme.muted)
                    }
                    Spacer()
                    if group.pending.isEmpty {
                        Image(systemName: "checkmark.circle.fill").font(.system(size: 14)).foregroundStyle(Theme.green)
                            .accessibilityLabel("All answered")
                    }
                    Image(systemName: open ? "chevron.up" : "chevron.down")
                        .font(.system(size: 13, weight: .bold)).foregroundStyle(Theme.muted)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint(open ? "Hides the separate sounds" : "Shows the separate sounds")
            HStack(spacing: 8) {
                RowButton(title: playing ? "Stop" : "Play", systemImage: playing ? "stop.fill" : "play.fill",
                          fill: playing ? Theme.yellow : Theme.raised,
                          foreground: playing ? Theme.selectionBg : Theme.text, action: play)
                if !group.pending.isEmpty {
                    RowButton(title: "Confirm", systemImage: "checkmark", fill: Theme.green,
                              foreground: Color(hex: 0x052417), action: confirm)
                        .accessibilityLabel("Confirm all \(group.pending.count) as guessed")
                }
                RowButton(title: "Tag all", systemImage: group.pending.isEmpty ? "tag" : "tag.fill",
                          fill: group.pending.isEmpty ? Theme.raised : Theme.teal,
                          foreground: group.pending.isEmpty ? Theme.text : Theme.bg, action: tag)
                Spacer(minLength: 0)
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 10)
        .background(playing ? Theme.selectionBg : Color.clear, in: RoundedRectangle(cornerRadius: 14))
        .overlay(RoundedRectangle(cornerRadius: 14).stroke(playing ? Theme.yellow : Color.clear, lineWidth: 1.5))
    }

    private var detail: String {
        let from = TimeText.time(group.start.timeIntervalSince1970)
        let to = TimeText.time(group.end.timeIntervalSince1970)
        var text = from == to ? from : "\(from) to \(to)"
        text += " · \(TimeText.duration(group.soundSeconds)) of sound"
        if group.mixed { text += " · mixed" }
        return text
    }
}

/// A compact capsule button for use inside a list row.
struct RowButton: View {
    let title: String
    let systemImage: String
    let fill: Color
    let foreground: Color
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Label(title, systemImage: systemImage)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(foreground)
                .padding(.horizontal, 14)
                .frame(minHeight: 44)
                .background(fill, in: Capsule())
        }
        .buttonStyle(.plain)
    }
}

/// The ten sound classes as a two-column grid of big buttons.
struct ClassGrid: View {
    var guess: String?
    var busy: String?
    var pick: (String) -> Void

    var body: some View {
        LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible())], spacing: 8) {
            ForEach(SoundClass.all, id: \.self) { cls in
                Button { pick(cls) } label: {
                    HStack(spacing: 10) {
                        Circle().fill(SoundClass.color(cls)).frame(width: 14, height: 14)
                        Text(cls == "other" ? "Something else" : SoundClass.title(cls))
                            .font(.system(size: 17, weight: cls == guess ? .bold : .semibold))
                            .foregroundStyle(Theme.text)
                            .lineLimit(2).minimumScaleFactor(0.8)
                        Spacer(minLength: 0)
                        if busy == cls { ProgressView().tint(Theme.text) }
                    }
                    .padding(.horizontal, 14)
                    .frame(maxWidth: .infinity, minHeight: 56)
                    .background(cls == guess ? Theme.alertBg : Theme.raised, in: RoundedRectangle(cornerRadius: 18))
                    .overlay(RoundedRectangle(cornerRadius: 18)
                        .stroke(cls == guess ? SoundClass.color(cls) : Color.clear, lineWidth: 1.5))
                }
                .buttonStyle(.plain)
                .disabled(busy != nil)
            }
        }
    }
}

/// Pick what a highlighted stretch of sound was. One tap saves it.
struct TagSheet: View {
    let roomID: Int
    let range: ClosedRange<Date>
    var guess: String?
    var onDone: () async -> Void

    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var audio = AudioService.shared
    @State private var saving: String?
    @State private var sharing: SharedClip?

    private var seconds: Double { range.upperBound.timeIntervalSince(range.lowerBound) }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("What was this?").font(.system(size: 30, weight: .bold)).kerning(-0.6)
                            .foregroundStyle(Theme.text)
                        Text(subtitle).font(.system(size: 15)).foregroundStyle(Theme.muted)
                    }
                    Spacer()
                    CircleButton(systemImage: "xmark", label: "Cancel") { dismiss() }
                }
                .padding(.horizontal, 6)

                Button {
                    Task {
                        if audio.isPlayingClip { audio.stopClip(); return }
                        await state.run {
                            let start = range.lowerBound.timeIntervalSince1970
                            try await audio.playClip(room: roomID, start: start,
                                                     end: min(range.upperBound.timeIntervalSince1970, start + 170))
                        }
                    }
                } label: {
                    Label(audio.isPlayingClip ? "Stop" : "Play it", systemImage: audio.isPlayingClip ? "stop.fill" : "play.fill")
                }
                .buttonStyle(PillStyle())

                Button {
                    Task {
                        await state.run {
                            let start = range.lowerBound.timeIntervalSince1970
                            let data = try await HubClient.shared.audio(
                                room: roomID, start: start,
                                end: min(range.upperBound.timeIntervalSince1970, start + 170))
                            let stamp = Int(start)
                            let url = FileManager.default.temporaryDirectory.appendingPathComponent("wren-clip-\(stamp).wav")
                            try data.write(to: url, options: .atomic)
                            sharing = SharedClip(url: url)
                        }
                    }
                } label: {
                    Label("Share this clip", systemImage: "square.and.arrow.up")
                        .font(.system(size: 15, weight: .medium)).foregroundStyle(Theme.teal)
                }
                .padding(.horizontal, 6)

                ClassGrid(guess: guess, busy: saving) { save($0) }

                Text("One tap saves it. Tag what you hear; which sounds alert you is a separate setting."
                     + (guess == nil ? "" : " Wren's guess is outlined."))
                    .font(.system(size: 13)).foregroundStyle(Theme.muted).padding(.horizontal, 6)
            }
            .padding(.horizontal, 16)
            .padding(.top, 24)
            .padding(.bottom, 20)
        }
        .background(Theme.card.ignoresSafeArea())
        .presentationBackground(Theme.card)
        .onDisappear { audio.stopClip() }
        .sheet(item: $sharing) { clip in ActivityView(items: [clip.url]) }
    }

    private var subtitle: String {
        var parts = [range.lowerBound.formatted(date: .omitted, time: .standard).lowercased(), TimeText.duration(seconds)]
        if let guess { parts.append("Wren guessed \(SoundClass.title(guess).lowercased())") }
        return parts.joined(separator: " · ")
    }

    private func save(_ cls: String) {
        saving = cls
        Task {
            await state.run {
                let _: SoundLabel = try await HubClient.shared.call(
                    "POST", "rooms/\(roomID)/labels",
                    body: ["start_ts": range.lowerBound.timeIntervalSince1970,
                           "end_ts": range.upperBound.timeIntervalSince1970, "cls": cls])
            }
            await onDone()
            dismiss()
        }
    }
}

/// Quick yes/no pass over what Wren heard. False alarms you flagged come first,
/// then anything that alerted, then its least certain calls.
struct ReviewView: View {
    let room: Room
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var audio = AudioService.shared
    @State private var queue: [SoundEvent] = []
    @State private var total = 0
    @State private var loaded = false
    @State private var correcting = false

    var body: some View {
        VStack(spacing: 14) {
            HStack(spacing: 14) {
                CircleButton(systemImage: "chevron.left", label: "Back") { dismiss() }
                VStack(spacing: 6) {
                    HStack {
                        Text("REVIEW")
                        Spacer()
                        if total > 0 { Text("\(min(total, total - queue.count + 1)) OF \(total)") }
                    }
                    .font(.system(size: 13, weight: .bold)).kerning(0.6).foregroundStyle(Theme.muted)
                    HStack(spacing: 4) {
                        ForEach(0..<max(1, min(total, 12)), id: \.self) { i in
                            let done = total - queue.count
                            let scaled = total <= 12 ? i : i * total / 12
                            Capsule()
                                .fill(scaled < done ? Theme.green : (scaled == done ? Theme.text : Theme.pressed))
                                .frame(height: 5)
                        }
                    }
                }
            }
            .padding(.top, 8)

            if let ev = queue.first {
                VStack(alignment: .leading, spacing: 16) {
                    HStack {
                        Text("\(room.name) · \(TimeText.time(ev.startTs))")
                            .font(.system(size: 17, weight: .semibold)).foregroundStyle(Theme.soft)
                        Spacer()
                        Text("\(Int(ev.confidence * 100))% SURE")
                            .font(.system(size: 13, weight: .bold)).kerning(0.6)
                            .foregroundStyle(ev.confidence < 0.7 ? Theme.amber : Theme.muted)
                    }
                    Text(SoundClass.question(ev.cls))
                        .font(.system(size: 44, weight: .bold)).kerning(-1).foregroundStyle(Theme.text)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(detail(ev)).font(.system(size: 16)).foregroundStyle(Theme.muted)
                    Spacer(minLength: 0)
                    LevelBars(values: shape(for: ev), color: SoundClass.color(ev.cls), height: 100)
                    Spacer(minLength: 0)
                    Button {
                        Task {
                            if audio.isPlayingClip { audio.stopClip(); return }
                            await state.run {
                                try await audio.playClip(room: room.id, start: ev.startTs - 1.5,
                                                         end: min(ev.endTs + 1.5, ev.startTs + 60))
                            }
                        }
                    } label: {
                        Label(audio.isPlayingClip ? "Stop" : "Play it", systemImage: audio.isPlayingClip ? "stop.fill" : "play.fill")
                    }
                    .buttonStyle(PillStyle(height: 56))
                }
                .padding(20)
                .frame(maxHeight: .infinity)
                .background(Theme.card, in: RoundedRectangle(cornerRadius: 30))

                HStack(spacing: 10) {
                    Button { correcting = true } label: { Text("No").font(.system(size: 22, weight: .bold)) }
                        .buttonStyle(BigAnswerStyle(fill: Theme.alertBg, foreground: Color(hex: 0xFFE1DC)))
                    Button { answer(ev, correct: true, cls: nil) } label: { Text("Yes").font(.system(size: 22, weight: .bold)) }
                        .buttonStyle(BigAnswerStyle(fill: Theme.green, foreground: Color(hex: 0x052417)))
                }
                HStack {
                    Text("No opens the list to say what it was.").font(.system(size: 14)).foregroundStyle(Theme.muted)
                    Spacer()
                    Button("Skip") {
                        audio.stopClip()
                        queue.removeFirst()
                        total -= 1
                    }
                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(Theme.teal)
                    .frame(minHeight: 44)
                }
                .padding(.horizontal, 6)
            } else if loaded {
                Spacer()
                Image(systemName: "checkmark.seal.fill").font(.system(size: 56)).foregroundStyle(Theme.green)
                Text("All caught up").font(.system(size: 30, weight: .bold)).foregroundStyle(Theme.text)
                Text("Nothing left to review for \(room.name).").foregroundStyle(Theme.muted)
                Spacer()
            } else {
                Spacer()
                ProgressView().tint(Theme.teal)
                Spacer()
            }
        }
        .padding(.horizontal, 16)
        .padding(.bottom, 12)
        .background(Theme.bg.ignoresSafeArea())
        .toolbar(.hidden, for: .navigationBar)
        .task { await load() }
        .onDisappear { audio.stopClip() }
        .sheet(isPresented: $correcting) {
            if let ev = queue.first {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        Text("What was it?").font(.system(size: 30, weight: .bold)).foregroundStyle(Theme.text)
                            .padding(.horizontal, 6)
                        ClassGrid(guess: nil, busy: nil) { cls in
                            correcting = false
                            answer(ev, correct: cls == ev.cls, cls: cls)
                        }
                    }
                    .padding(.horizontal, 16).padding(.top, 28)
                }
                .presentationBackground(Theme.card)
                .presentationDetents([.large])
            }
        }
    }

    private func detail(_ ev: SoundEvent) -> String {
        var text = TimeText.duration(ev.duration) + "."
        if ev.flagged == true { text += " You pressed Not a cry on this one." }
        else if ev.alerted { text += " This alerted you." }
        else if ev.wouldAlert { text += " This would have alerted you." }
        else { text += " It did not alert you." }
        return text
    }

    /// A stand-in outline of the sound (louder in the middle), stable per event.
    private func shape(for ev: SoundEvent) -> [Double] {
        (0..<25).map { i in
            let edge = i < 5 || i > 19
            let wobble = Double((ev.id * 31 + i * 17) % 10) / 10
            return edge ? 0.08 + wobble * 0.05 : 0.35 + wobble * 0.65
        }
    }

    private func load() async {
        await state.run {
            queue = try await HubClient.shared.call("GET", "rooms/\(room.id)/events",
                                                    query: ["unreviewed": "true", "limit": "200"])
        }
        total = queue.count
        loaded = true
    }

    private func answer(_ ev: SoundEvent, correct: Bool, cls: String?) {
        audio.stopClip()
        queue.removeAll { $0.id == ev.id }
        Task {
            await state.run {
                var body: [String: Any] = ["correct": correct]
                if let cls, !correct { body["cls"] = cls }
                let _: ReviewResponse = try await HubClient.shared.call("POST", "events/\(ev.id)/review", body: body)
            }
            if queue.isEmpty { await state.refresh() }
        }
    }
}

struct BigAnswerStyle: ButtonStyle {
    var fill: Color
    var foreground: Color

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .foregroundStyle(foreground)
            .frame(maxWidth: .infinity, minHeight: 72)
            .background(fill, in: RoundedRectangle(cornerRadius: 26))
            .opacity(configuration.isPressed ? 0.7 : 1)
    }
}


/// One saved clip handed to the iPhone share sheet.
struct SharedClip: Identifiable {
    let id = UUID()
    let url: URL
}

struct ActivityView: UIViewControllerRepresentable {
    let items: [Any]
    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }
    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}
