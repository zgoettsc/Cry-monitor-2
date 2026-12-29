import SwiftUI

/// Full-screen live listening.
struct ListenView: View {
    let roomID: Int
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var audio = AudioService.shared
    @State private var tagRange: ClosedRange<Date>?

    private var room: Room? { state.rooms.first { $0.id == roomID } }

    var body: some View {
        let active = room?.active
        let loud = room?.needsAttention == true
        let barColor = loud ? Theme.alertLine : Theme.teal
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                CircleButton(systemImage: "chevron.down", label: "Close") { close() }
                Spacer()
                HStack(spacing: 8) {
                    Circle().fill(Color(hex: 0xFF6B57)).frame(width: 8, height: 8)
                    Text("LIVE").font(.system(size: 13, weight: .bold)).kerning(0.8)
                        .foregroundStyle(Color(hex: 0xFFB3A8))
                }
                .padding(.horizontal, 12).padding(.vertical, 7)
                .background(Theme.alertBg, in: Capsule())
                .opacity(audio.liveRoom == roomID ? 1 : 0.4)
                Spacer()
                Color.clear.frame(width: 44, height: 44)
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)

            VStack(alignment: .leading, spacing: 4) {
                Text(room?.name ?? "").font(.system(size: 17, weight: .semibold)).foregroundStyle(Theme.muted)
                Text(active.map { SoundClass.gerund($0.cls) } ?? "Quiet")
                    .font(.system(size: 52, weight: .bold)).kerning(-1.2).foregroundStyle(Theme.text)
                if let active {
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        Text(TimeText.duration(context.date.timeIntervalSince1970 - active.startTs))
                            .font(.system(size: 17)).foregroundStyle(loud ? Theme.alertText : Theme.muted)
                    }
                } else {
                    Text(room?.quietText ?? "Only the sound machine").font(.system(size: 17)).foregroundStyle(Theme.muted)
                }
            }
            .padding(.horizontal, 22)
            .padding(.top, 26)

            Spacer()
            VStack(spacing: 18) {
                LevelBars(values: audio.levels.map(Double.init), color: barColor, height: 150)
                VStack(spacing: 8) {
                    HStack {
                        Text(room?.machineOn == false ? "Quiet room" : "Sound machine").foregroundStyle(Theme.muted)
                        Spacer()
                        Text(noveltyText).fontWeight(.semibold).foregroundStyle(Theme.text)
                    }
                    .font(.system(size: 14))
                    GeometryReader { geo in
                        let extra = min(1, max(0, (room?.novelty ?? 0) / 30))
                        HStack(spacing: 0) {
                            Rectangle().fill(Theme.dim).frame(width: geo.size.width * 0.34)
                            Rectangle().fill(barColor).frame(width: geo.size.width * 0.66 * extra)
                            Spacer(minLength: 0)
                        }
                        .background(Theme.raised)
                        .clipShape(Capsule())
                    }
                    .frame(height: 8)
                }
            }
            .padding(.horizontal, 22)
            Spacer()

            VStack(spacing: 10) {
                HStack(spacing: 10) {
                    Button {
                        let now = Date()
                        tagRange = now.addingTimeInterval(-15)...now
                    } label: { Label("Tag this", systemImage: "tag") }
                        .buttonStyle(PillStyle())
                    Button("Snooze 15 min") { Task { await state.snooze(room: roomID, minutes: 15) } }
                        .buttonStyle(PillStyle())
                }
                Button { close() } label: { Label("Stop listening", systemImage: "stop.fill") }
                    .buttonStyle(PillStyle(fill: Theme.text, foreground: Theme.bg, height: 60))
                Text("Keeps playing with the screen locked")
                    .font(.system(size: 13)).foregroundStyle(Theme.muted)
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 12)
        }
        .background(Theme.bg.ignoresSafeArea())
        .task { await audio.startLive(room: roomID) }
        .task {
            while !Task.isCancelled {
                await state.refreshRooms()
                try? await Task.sleep(for: .seconds(2))
            }
        }
        .onChange(of: audio.liveError) { _, err in
            if let err {
                state.errorMessage = err
                audio.liveError = nil
            }
        }
        .sheet(item: Binding(get: { tagRange.map(TagTarget.init) }, set: { tagRange = $0?.range })) { target in
            TagSheet(roomID: roomID, range: target.range, guess: room?.active?.cls) {}
                .presentationDetents([.large])
        }
    }

    private var noveltyText: String {
        let n = Int((room?.novelty ?? 0).rounded())
        return n < 2 ? "nothing above it" : "+\(n) dB above it"
    }

    private func close() {
        audio.stopLive()
        dismiss()
    }
}

struct TagTarget: Identifiable {
    let range: ClosedRange<Date>
    var id: Double { range.lowerBound.timeIntervalSince1970 }
}
