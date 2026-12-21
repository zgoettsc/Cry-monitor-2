import SwiftUI

struct RoomView: View {
    let roomID: Int
    @Environment(AppState.self) private var state
    @State private var audio = AudioService.shared

    @State private var hours: Double = 12
    @State private var endDate = Date()
    @State private var followNow = true
    @State private var timeline: Timeline?
    @State private var selection: ClosedRange<Date>?
    @State private var tagging = false
    @State private var loading = false

    private var room: Room? { state.rooms.first { $0.id == roomID } }
    private var range: ClosedRange<Date> { endDate.addingTimeInterval(-hours * 3600)...endDate }

    var body: some View {
        List {
            if let room {
                Section { statusRow(room) }

                Section {
                    Picker("Span", selection: $hours) {
                        Text("1h").tag(1.0)
                        Text("3h").tag(3.0)
                        Text("12h").tag(12.0)
                        Text("24h").tag(24.0)
                    }
                    .pickerStyle(.segmented)
                    .listRowSeparator(.hidden)

                    if let timeline {
                        TimelineChart(timeline: timeline, range: range, selection: $selection)
                            .frame(height: 200)
                            .listRowSeparator(.hidden)
                    } else {
                        ProgressView().frame(maxWidth: .infinity, minHeight: 200)
                    }

                    HStack {
                        Button { page(-1) } label: { Image(systemName: "chevron.left") }
                        Spacer()
                        Text(rangeTitle).font(.footnote).foregroundStyle(.secondary)
                        Spacer()
                        Button { page(1) } label: { Image(systemName: "chevron.right") }.disabled(followNow)
                    }
                    .buttonStyle(.borderless)

                    if let selection { selectionBar(selection) }
                } header: {
                    Text("Sound above the sound machine")
                } footer: {
                    Text("Tap a moment or drag across a stretch, then play it or tag what it was. Tags are what teach Wren.")
                }

                if room.unreviewed > 0 {
                    Section {
                        NavigationLink {
                            ReviewView(room: room)
                        } label: {
                            Label("Review \(room.unreviewed) sound\(room.unreviewed == 1 ? "" : "s")", systemImage: "checklist")
                        }
                    }
                }

                if let events = timeline?.events, !events.isEmpty {
                    Section("Detected in this span") {
                        ForEach(Array(events.reversed().prefix(40))) { ev in
                            Button {
                                selection = ev.start...max(ev.end, ev.start.addingTimeInterval(1))
                            } label: { EventRow(event: ev) }
                            .buttonStyle(.plain)
                        }
                    }
                }
            } else {
                ContentUnavailableView("Room not found", systemImage: "questionmark")
            }
        }
        .navigationTitle(room?.name ?? "Room")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            if let room {
                ToolbarItemGroup(placement: .topBarTrailing) {
                    Button {
                        Task {
                            if audio.liveRoom == roomID { audio.stopLive() } else { await audio.startLive(room: roomID) }
                        }
                    } label: {
                        Image(systemName: audio.liveRoom == roomID ? "speaker.wave.3.fill" : "speaker.wave.2")
                    }
                    NavigationLink { RoomSettingsView(room: room) } label: { Image(systemName: "slider.horizontal.3") }
                }
            }
        }
        .task(id: "\(hours)-\(endDate.timeIntervalSince1970)") { await load() }
        .refreshable { await reload() }
        .sheet(isPresented: $tagging) {
            if let selection {
                TagSheet(roomID: roomID, range: selection) { await reload() }
                    .presentationDetents([.medium, .large])
            }
        }
        .onChange(of: audio.liveError) { _, err in
            if let err { state.errorMessage = err; audio.liveError = nil }
        }
        .onDisappear { audio.stopClip() }
    }

    private func statusRow(_ room: Room) -> some View {
        HStack(spacing: 10) {
            Circle().fill(room.online ? Color.green : Color.gray.opacity(0.5)).frame(width: 10, height: 10)
            VStack(alignment: .leading, spacing: 2) {
                Text(room.online ? "Monitor online" : (room.nodes.isEmpty ? "No monitor attached" : "Monitor offline"))
                Text(room.shadowMode ? "Learning mode: sounds are logged, no alerts are sent."
                                     : "Alerting on: " + room.alertClasses.map(SoundClass.title).joined(separator: ", "))
                    .font(.footnote).foregroundStyle(.secondary)
            }
            Spacer()
            if audio.liveRoom == roomID {
                Label("Live", systemImage: "dot.radiowaves.left.and.right").font(.footnote).foregroundStyle(.red)
            }
        }
    }

    private func selectionBar(_ sel: ClosedRange<Date>) -> some View {
        let seconds = sel.upperBound.timeIntervalSince(sel.lowerBound)
        return HStack {
            VStack(alignment: .leading) {
                Text(sel.lowerBound.formatted(date: .omitted, time: .standard)).font(.subheadline.monospacedDigit())
                Text(seconds < 90 ? "\(Int(seconds)) seconds" : "\(Int(seconds / 60)) min").font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            Button {
                Task {
                    if audio.isPlayingClip { audio.stopClip(); return }
                    await state.run {
                        let start = sel.lowerBound.timeIntervalSince1970
                        try await audio.playClip(room: roomID, start: start, end: min(sel.upperBound.timeIntervalSince1970, start + 170))
                    }
                }
            } label: { Label(audio.isPlayingClip ? "Stop" : "Play", systemImage: audio.isPlayingClip ? "stop.fill" : "play.fill") }
            .buttonStyle(.bordered)
            Button { tagging = true } label: { Label("Tag", systemImage: "tag.fill") }
                .buttonStyle(.borderedProminent)
                .disabled(seconds > 600)
            Button { selection = nil } label: { Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary) }
                .buttonStyle(.borderless)
        }
    }

    private var rangeTitle: String {
        let f = Date.FormatStyle(date: .abbreviated, time: .shortened)
        return "\(range.lowerBound.formatted(f)) – \(followNow ? "now" : range.upperBound.formatted(date: .omitted, time: .shortened))"
    }

    private func page(_ direction: Double) {
        let moved = endDate.addingTimeInterval(direction * hours * 3600 * 0.8)
        if moved >= Date() {
            endDate = Date(); followNow = true
        } else {
            endDate = moved; followNow = false
        }
        selection = nil
    }

    private func reload() async {
        if followNow { endDate = Date() }
        await load()
        await state.refresh()
    }

    private func load() async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        let r = range
        await state.run {
            timeline = try await HubClient.shared.timeline(room: roomID, start: r.lowerBound, end: r.upperBound)
        }
    }
}

struct EventRow: View {
    let event: SoundEvent

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: SoundClass.symbol(event.cls))
                .foregroundStyle(SoundClass.color(event.cls))
                .frame(width: 26)
            VStack(alignment: .leading, spacing: 2) {
                Text("\(SoundClass.title(event.cls)) · \(Int(event.duration))s")
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if event.alerted {
                Image(systemName: "bell.fill").foregroundStyle(.red)
            } else if event.wouldAlert {
                Image(systemName: "bell.slash").foregroundStyle(.orange)
            }
            if let ok = event.reviewedCorrect {
                Image(systemName: ok ? "checkmark.circle.fill" : "pencil.circle.fill")
                    .foregroundStyle(ok ? .green : .blue)
            }
        }
        .contentShape(Rectangle())
    }

    private var detail: String {
        var parts = [event.start.formatted(date: .omitted, time: .standard), "\(Int(event.confidence * 100))% sure"]
        if event.wouldAlert && !event.alerted, let why = event.suppressed {
            parts.append("not sent: " + why.replacingOccurrences(of: "_", with: " "))
        }
        return parts.joined(separator: " · ")
    }
}

/// Pick what a highlighted stretch of sound was.
struct TagSheet: View {
    let roomID: Int
    let range: ClosedRange<Date>
    var onDone: () async -> Void

    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var saving: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(SoundClass.all, id: \.self) { cls in
                        Button {
                            save(cls)
                        } label: {
                            HStack {
                                Image(systemName: SoundClass.symbol(cls)).foregroundStyle(SoundClass.color(cls)).frame(width: 28)
                                Text(SoundClass.title(cls)).foregroundStyle(.primary)
                                Spacer()
                                if saving == cls { ProgressView() }
                            }
                        }
                        .disabled(saving != nil)
                    }
                } header: {
                    Text("What was this?")
                } footer: {
                    Text("Tag exactly what you hear. Whether it alerts you is a separate setting.")
                }
            }
            .navigationTitle("\(Int(range.upperBound.timeIntervalSince(range.lowerBound))) seconds")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } } }
        }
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

/// Quick yes/no pass over what the model heard. The least certain come first.
struct ReviewView: View {
    let room: Room
    @Environment(AppState.self) private var state
    @State private var audio = AudioService.shared
    @State private var queue: [SoundEvent] = []
    @State private var loaded = false
    @State private var correcting = false

    var body: some View {
        VStack(spacing: 20) {
            if let ev = queue.first {
                Spacer()
                Image(systemName: SoundClass.symbol(ev.cls))
                    .font(.system(size: 56))
                    .foregroundStyle(SoundClass.color(ev.cls))
                Text("Was this a \(SoundClass.title(ev.cls).lowercased())?").font(.title2.bold())
                Text("\(ev.start.formatted(date: .abbreviated, time: .standard)) · \(Int(ev.duration))s · \(Int(ev.confidence * 100))% sure")
                    .font(.footnote).foregroundStyle(.secondary)
                if ev.wouldAlert {
                    Label(ev.alerted ? "This alerted you" : "This would have alerted you", systemImage: "bell.fill")
                        .font(.footnote).foregroundStyle(.orange)
                }
                Button {
                    Task {
                        if audio.isPlayingClip { audio.stopClip(); return }
                        await state.run {
                            try await audio.playClip(room: room.id, start: ev.startTs - 1.5, end: min(ev.endTs + 1.5, ev.startTs + 60))
                        }
                    }
                } label: {
                    Label(audio.isPlayingClip ? "Stop" : "Play", systemImage: audio.isPlayingClip ? "stop.fill" : "play.fill")
                        .frame(maxWidth: .infinity).padding(.vertical, 6)
                }
                .buttonStyle(.bordered)
                Spacer()
                HStack(spacing: 12) {
                    Button { correcting = true } label: {
                        Text("No").frame(maxWidth: .infinity).padding(.vertical, 8)
                    }
                    .buttonStyle(.bordered).tint(.red)
                    Button { answer(ev, correct: true, cls: nil) } label: {
                        Text("Yes").frame(maxWidth: .infinity).padding(.vertical, 8)
                    }
                    .buttonStyle(.borderedProminent).tint(.green)
                }
                Text("\(queue.count) left").font(.caption).foregroundStyle(.secondary)
            } else if loaded {
                ContentUnavailableView("All caught up", systemImage: "checkmark.seal.fill",
                                       description: Text("Nothing left to review for \(room.name)."))
            } else {
                ProgressView()
            }
        }
        .padding()
        .navigationTitle("Review")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .onDisappear { audio.stopClip() }
        .confirmationDialog("What was it?", isPresented: $correcting, titleVisibility: .visible) {
            if let ev = queue.first {
                ForEach(SoundClass.all.filter { $0 != ev.cls }, id: \.self) { cls in
                    Button(SoundClass.title(cls)) { answer(ev, correct: false, cls: cls) }
                }
            }
        }
    }

    private func load() async {
        await state.run {
            queue = try await HubClient.shared.call("GET", "rooms/\(room.id)/events",
                                                    query: ["unreviewed": "true", "limit": "200"])
        }
        loaded = true
    }

    private func answer(_ ev: SoundEvent, correct: Bool, cls: String?) {
        audio.stopClip()
        queue.removeAll { $0.id == ev.id }
        Task {
            await state.run {
                var body: [String: Any] = ["correct": correct]
                if let cls { body["cls"] = cls }
                let _: ReviewResponse = try await HubClient.shared.call("POST", "events/\(ev.id)/review", body: body)
            }
            if queue.isEmpty { await state.refresh() }
        }
    }
}
