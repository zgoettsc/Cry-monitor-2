import SwiftUI

struct ListenTarget: Identifiable {
    let id: Int
}

/// The main screen: one glance tells you whether anyone needs you.
struct HomeView: View {
    @Environment(AppState.self) private var state
    @State private var path: [Int] = []
    @State private var showHub = false
    @State private var listening: ListenTarget?
    @State private var reviewingID: Int?

    var body: some View {
        NavigationStack(path: $path) {
            VStack(spacing: 0) {
                header
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        headline
                        ForEach(state.rooms) { room in
                            RoomTile(room: room,
                                     open: { path.append(room.id) },
                                     listen: { listening = ListenTarget(id: room.id) })
                        }
                        if state.rooms.isEmpty && state.hubReachable {
                            Button("Open the Hub to add a room") { showHub = true }
                                .buttonStyle(PillStyle())
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.bottom, 16)
                }
                .refreshable { await state.refresh() }
                reviewBar
            }
            .background(Theme.bg.ignoresSafeArea())
            .toolbar(.hidden, for: .navigationBar)
            .navigationDestination(for: Int.self) { RoomView(roomID: $0) }
            .navigationDestination(item: $reviewingID) { id in
                if let room = state.rooms.first(where: { $0.id == id }) { ReviewView(room: room) }
            }
        }
        .sheet(isPresented: $showHub, onDismiss: { Task { await state.refresh() } }) {
            NavigationStack { HubView() }
        }
        .fullScreenCover(item: $listening) { target in
            ListenView(roomID: target.id)
        }
        .task {
            // Keep the live status fresh while the app is open.
            while !Task.isCancelled {
                await state.refreshRooms()
                try? await Task.sleep(for: .seconds(4))
            }
        }
        .onChange(of: state.openRoomID) { _, id in
            if let id {
                path = [id]
                state.openRoomID = nil
            }
        }
        .onChange(of: state.listenRoomID) { _, id in
            if let id {
                listening = ListenTarget(id: id)
                state.listenRoomID = nil
            }
        }
    }

    private var header: some View {
        HStack {
            TimelineView(.periodic(from: .now, by: 20)) { context in
                Text(context.date.formatted(.dateTime.weekday(.abbreviated).day().month(.abbreviated))
                     .uppercased() + " · " + context.date.formatted(date: .omitted, time: .shortened))
                    .font(.system(size: 15, weight: .semibold)).kerning(0.4)
                    .foregroundStyle(Theme.muted)
            }
            Spacer()
            CircleButton(systemImage: "slider.horizontal.3", label: "Hub and settings") { showHub = true }
        }
        .padding(.horizontal, 22)
        .padding(.top, 8)
    }

    private var headline: some View {
        let (title, detail) = headlineText
        return VStack(alignment: .leading, spacing: 6) {
            Text(title)
                .font(.system(size: 46, weight: .bold)).kerning(-1)
                .foregroundStyle(Theme.text)
                .fixedSize(horizontal: false, vertical: true)
            Text(detail).font(.system(size: 17)).foregroundStyle(Theme.muted)
        }
        .padding(.horizontal, 6)
        .padding(.top, 14)
        .padding(.bottom, 8)
    }

    private var headlineText: (String, String) {
        let rooms = state.rooms
        if !state.hubChecked && !rooms.isEmpty {
            return ("Checking your hub…", "Showing your rooms as last seen until it answers.")
        }
        if !state.hubReachable {
            return ("Can't reach your hub", rooms.isEmpty
                ? "Your rooms and settings are safe on the hub. They'll be back when your phone can reach it."
                : "Showing your rooms as last seen. Live status needs your home network or remote access.")
        }
        if rooms.isEmpty { return ("Welcome", "Add a room and a monitor to start listening.") }
        let needing = rooms.filter(\.needsAttention)
        if let first = needing.first, let a = first.active {
            let title = needing.count == 1 ? "One room needs you" : "\(needing.count) rooms need you"
            let how = TimeText.duration(Date().timeIntervalSince1970 - a.startTs)
            return (title, "\(first.name) has been \(SoundClass.gerund(a.cls).lowercased()) for \(how).")
        }
        // A room nobody is listening to outranks anything a working room hears.
        if let off = rooms.first(where: { $0.deaf }) {
            return ("Check a monitor", off.micSilent
                ? "\(off.name)'s microphone is sending no sound. This room is not being listened to."
                : "\(off.name)'s monitor is offline. This room is not being listened to.")
        }
        if let stirring = rooms.first(where: { $0.active != nil }), let a = stirring.active {
            return ("Something's stirring", "\(stirring.name): \(SoundClass.gerund(a.cls).lowercased()). Not an alert.")
        }
        if let last = rooms.compactMap({ $0.lastEvent?.endTs }).max() {
            return ("All quiet", "Nothing since \(TimeText.time(last)).")
        }
        return ("All quiet", "Nothing heard yet.")
    }

    @ViewBuilder private var reviewBar: some View {
        let total = state.rooms.reduce(0) { $0 + $1.unreviewed }
        if total > 0, let target = state.rooms.max(by: { $0.unreviewed < $1.unreviewed }) {
            Button {
                reviewingID = target.id
            } label: {
                HStack {
                    Text("\(total) sound\(total == 1 ? "" : "s") to review")
                    Spacer()
                    Image(systemName: "chevron.right").font(.system(size: 15, weight: .bold))
                }
                .padding(.horizontal, 20)
            }
            .buttonStyle(PillStyle())
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        }
    }
}

/// One room on the home screen. Turns red while a sound that alerts is in progress.
struct RoomTile: View {
    let room: Room
    var open: () -> Void
    var listen: () -> Void
    @Environment(AppState.self) private var state

    private var bars: [Double] {
        let recent = room.recent ?? []
        let padded = Array(repeating: 0.0, count: max(0, 27 - recent.count)) + recent.suffix(27)
        return padded.map { min(1, $0 / 22) }
    }

    var body: some View {
        if room.needsAttention, let active = room.active {
            alertTile(active)
        } else {
            quietTile
        }
    }

    private func alertTile(_ active: ActiveSound) -> some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text(room.name).font(.system(size: 17, weight: .semibold)).foregroundStyle(Theme.alertText)
                Spacer()
                StatusBadge(text: active.alerted ? "ALERT SENT" : "WOULD ALERT", color: Color(hex: 0xFF6B57),
                            textColor: Color(hex: 0xFFB3A8))
            }
            HStack(alignment: .lastTextBaseline) {
                Text(SoundClass.gerund(active.cls))
                    .font(.system(size: 44, weight: .bold)).kerning(-1).foregroundStyle(.white)
                Spacer()
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    Text(TimeText.clock(context.date.timeIntervalSince1970 - active.startTs))
                        .font(.system(size: 28, weight: .semibold)).monospacedDigit()
                        .foregroundStyle(Theme.alertText)
                }
            }
            LevelBars(values: bars, color: Theme.alertLine, height: 46)
            HStack(spacing: 10) {
                Button(action: listen) { Label("Listen", systemImage: "speaker.wave.2.fill") }
                    .buttonStyle(PillStyle(fill: .white, foreground: Theme.alertBg))
                Button("Snooze 15 min") { Task { await state.snooze(room: room.id, minutes: 15) } }
                    .buttonStyle(PillStyle(fill: Theme.alertRaised, foreground: Color(hex: 0xFFE1DC)))
            }
        }
        .padding(20)
        .background(Theme.alertBg, in: RoundedRectangle(cornerRadius: 26))
        .overlay(RoundedRectangle(cornerRadius: 26).stroke(Theme.alertLine, lineWidth: 1.5))
        .contentShape(RoundedRectangle(cornerRadius: 26))
        .onTapGesture(perform: open)
    }

    /// "Quiet" only means something when a monitor is actually listening.
    private var headline: String {
        if room.nodes.isEmpty { return "Waiting" }
        if !room.online { return "Offline" }
        if room.micSilent { return "Mic silent" }
        return room.active.map { SoundClass.gerund($0.cls) } ?? "Quiet"
    }

    private var quietTile: some View {
        Button(action: open) {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Text(room.name).font(.system(size: 17, weight: .semibold)).foregroundStyle(Theme.soft)
                    Spacer()
                    badge
                }
                HStack(alignment: .lastTextBaseline) {
                    Text(headline)
                        .font(.system(size: 44, weight: .bold)).kerning(-1).foregroundStyle(Theme.text)
                        .lineLimit(1).minimumScaleFactor(0.6)
                    Spacer()
                    Text(lastText).font(.system(size: 15)).foregroundStyle(Theme.muted)
                }
                LevelBars(values: bars, color: Theme.dim, height: 14)
            }
            .padding(20)
            .background(Theme.card, in: RoundedRectangle(cornerRadius: 26))
        }
        .buttonStyle(.plain)
    }

    private var badge: StatusBadge {
        if room.nodes.isEmpty { return StatusBadge(text: "NO MONITOR", color: Theme.dim) }
        if !room.online { return StatusBadge(text: "OFFLINE", color: Theme.dim) }
        if room.micSilent { return StatusBadge(text: "NO SOUND", color: Theme.amber, textColor: Theme.amber) }
        if room.shadowMode { return StatusBadge(text: "LEARNING", color: Theme.amber, textColor: Theme.amber) }
        if room.alertsPaused == true { return StatusBadge(text: "ALERTS PAUSED", color: Theme.amber, textColor: Theme.amber) }
        return StatusBadge(text: "LISTENING", color: Theme.green)
    }

    private var lastText: String {
        guard let last = room.lastEvent else { return "" }
        return "\(SoundClass.title(last.cls).lowercased()) \(TimeText.time(last.startTs)), \(TimeText.duration(last.endTs - last.startTs))"
    }
}
