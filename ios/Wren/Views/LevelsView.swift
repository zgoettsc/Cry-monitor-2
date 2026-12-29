import SwiftUI

/// What the tags say about how loud each kind of sound is in a room, with the
/// two loudness settings that can act on it. Both settings are plain numbers:
/// put the old one back, or use "Put both back to normal", to undo.
struct LevelsView: View {
    let room: Room
    @Environment(AppState.self) private var state

    @State private var levels: RoomLevels?
    @State private var saving = false

    private var isOwner: Bool { state.user?.isOwner == true }

    var body: some View {
        Form {
            Group {
                if let levels {
                    kindsSection(levels)
                    suggestionSection(levels)
                    hideSection(levels)
                    triggerSection(levels)
                    if levels.hideBelowDb > 0 || levels.triggerDb != levels.defaultTriggerDb {
                        Section {
                            Button("Put both back to normal") {
                                save(["trigger_db": levels.defaultTriggerDb, "hide_below_db": 0])
                            }
                            .disabled(!isOwner || saving)
                        } footer: {
                            Text("Shows every sound again and starts clips at \(db(levels.defaultTriggerDb)).")
                        }
                    }
                } else {
                    ProgressView()
                }
            }
            .listRowBackground(Theme.card)
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("What Wren has learned")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
    }

    private func kindsSection(_ levels: RoomLevels) -> some View {
        Section {
            if levels.kinds.isEmpty {
                Text("No tags yet. Tag some sounds and their levels will show here.").foregroundStyle(.secondary)
            }
            ForEach(levels.kinds) { kind in
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        Circle().fill(SoundClass.color(kind.cls)).frame(width: 10, height: 10)
                        Text(SoundClass.title(kind.cls)).fontWeight(.semibold)
                        Spacer()
                        Text("\(kind.count) tagged").foregroundStyle(.secondary)
                    }
                    Text("Quietest \(db(kind.quietest)) · typical \(db(kind.typical)) · loudest \(db(kind.loudest))")
                        .font(.system(size: 14)).foregroundStyle(.secondary)
                }
                .padding(.vertical, 2)
            }
        } header: {
            Text("How loud each kind has been")
        } footer: {
            Text("All figures are dB above the sound machine. Quietest and typical are the steady level while the sound was going on; loudest is its peak. A sound under \(db(levels.triggerDb)) is not recorded as a clip, so these can only show it is safe to go up, never that the level is already too high. Sounds tagged while the sound machine was off are left out.")
        }
    }

    private func suggestionSection(_ levels: RoomLevels) -> some View {
        let s = levels.suggestion
        return Section {
            if s.ready, let quietest = s.quietest, let safe = s.safeDb {
                if safe > levels.defaultTriggerDb {
                    Text("The quietest crying, screaming or calling out so far was \(db(quietest)). Sounds under \(db(safe)) are safe to hide or skip.")
                } else {
                    Text("The quietest crying, screaming or calling out so far was \(db(quietest)). That is too close to \(db(levels.defaultTriggerDb)) to raise anything safely.")
                }
            } else {
                Text("Not enough to go on yet. A suggestion needs \(s.needTags) tagged cries, screams or calls across \(s.needNights) nights. So far: \(s.tags) across \(s.nights) night\(s.nights == 1 ? "" : "s").")
                    .foregroundStyle(.secondary)
            }
        } header: {
            Text("Suggestion")
        } footer: {
            Text("Nothing changes by itself. You decide below.")
        }
    }

    private func hideSection(_ levels: RoomLevels) -> some View {
        Section {
            Stepper(levels.hideBelowDb > 0 ? "Hide sounds under \(db(levels.hideBelowDb))" : "Show every sound",
                    onIncrement: { save(["hide_below_db": levels.hideBelowDb > 0 ? min(15, levels.hideBelowDb + 0.5) : 4.5]) },
                    onDecrement: { save(["hide_below_db": levels.hideBelowDb <= 4.5 ? 0 : levels.hideBelowDb - 0.5]) })
                .disabled(!isOwner || saving)
            if let safe = levels.suggestion.safeDb, levels.suggestion.ready, safe > levels.defaultTriggerDb,
               levels.hideBelowDb != safe {
                Button("Use the suggested \(db(safe))") { save(["hide_below_db": safe]) }
                    .disabled(!isOwner || saving)
            }
        } header: {
            Text("Hide quiet sounds (safer)")
        } footer: {
            Text("Quiet sounds are still heard and recorded. They are left out of the list and the review count, and the list has a button to show them. Crying, screaming, calling out and anything that would alert are never hidden.")
        }
    }

    private func triggerSection(_ levels: RoomLevels) -> some View {
        Section {
            Stepper("Start a clip at \(db(levels.triggerDb))",
                    onIncrement: { save(["trigger_db": min(12, levels.triggerDb + 0.5)]) },
                    onDecrement: { save(["trigger_db": max(3, levels.triggerDb - 0.5)]) })
                .disabled(!isOwner || saving)
        } header: {
            Text("Where clips start")
        } footer: {
            Text("Raising this means quieter sounds are not made into clips at all, so they cannot be tagged and cannot alert, even if one is a quiet cry. It applies to sounds from now on. The room's full audio is still kept, and putting the number back restores the old behaviour.")
        }
    }

    private func db(_ v: Double) -> String {
        v == v.rounded() ? "\(Int(v)) dB" : String(format: "%.1f dB", v)
    }

    private func load() async {
        await state.run {
            levels = try await HubClient.shared.call("GET", "rooms/\(room.id)/levels")
        }
    }

    private func save(_ body: [String: Any]) {
        guard !saving else { return }
        saving = true
        Task {
            await state.run {
                levels = try await HubClient.shared.call("PUT", "rooms/\(room.id)/levels", body: body)
            }
            saving = false
            await state.refresh()
        }
    }
}
