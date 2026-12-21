import SwiftUI

/// Alert settings for one room: what alerts, how sensitive, when, and which tone.
struct RoomSettingsView: View {
    let room: Room
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss

    @State private var prefs: AlertPrefs?
    @State private var model: ModelInfo?
    @State private var name = ""
    @State private var shadow = true
    @State private var alertClasses: Set<String> = []
    @State private var roomSensitivity = 0.5
    @State private var training = false
    @State private var calibrating = false
    @State private var confirmDelete = false

    private var isOwner: Bool { state.user?.isOwner == true }
    private var current: Room { state.rooms.first { $0.id == room.id } ?? room }

    var body: some View {
        Form {
            Group {
            if let prefs = Binding($prefs) {
                Section {
                    Toggle("Alert me for this room", isOn: prefs.enabled)
                    VStack(alignment: .leading) {
                        Text("Sensitivity: \(sensitivityWord(prefs.wrappedValue.sensitivity ?? roomSensitivity))")
                        Slider(value: Binding(get: { prefs.wrappedValue.sensitivity ?? roomSensitivity },
                                              set: { prefs.wrappedValue.sensitivity = $0 }), in: 0...1, step: 0.05)
                    }
                    Stepper("Alert after \(prefs.wrappedValue.minDurationS) seconds",
                            value: prefs.minDurationS, in: 3...120, step: prefs.wrappedValue.minDurationS < 20 ? 1 : 5)
                    Stepper("Repeat every \(prefs.wrappedValue.realertMinutes) min while it continues",
                            value: prefs.realertMinutes, in: 1...60)
                    Picker("Alert tone", selection: prefs.tone) {
                        ForEach(Tone.all, id: \.self) { Text(Tone.title($0)).tag($0) }
                    }
                } header: {
                    Text("My alerts")
                } footer: {
                    Text("Higher sensitivity alerts when Wren is less sure. Each person sets their own.")
                }

                Section {
                    if prefs.wrappedValue.schedules.isEmpty {
                        Text("Always on").foregroundStyle(.secondary)
                    }
                    ForEach(prefs.wrappedValue.schedules.indices, id: \.self) { i in
                        ScheduleEditor(schedule: Binding(
                            get: { prefs.wrappedValue.schedules[i] },
                            set: { prefs.wrappedValue.schedules[i] = $0 }))
                    }
                    .onDelete { prefs.wrappedValue.schedules.remove(atOffsets: $0) }
                    Button("Add a time window") {
                        prefs.wrappedValue.schedules.append(Schedule(days: Array(0...6), start: "19:00", end: "07:00"))
                    }
                } header: {
                    Text("When to alert me")
                } footer: {
                    Text("With no windows, alerts can come at any time. Swipe a window to remove it.")
                }

                Section {
                    snoozeRow(prefs.wrappedValue)
                }
            } else {
                ProgressView()
            }

            if isOwner {
                Section {
                    Toggle("Learning mode (no alerts)", isOn: $shadow)
                    FlowLayout(spacing: 8) {
                        ForEach(SoundClass.all.filter { $0 != "background" && $0 != "other" }, id: \.self) { cls in
                            let on = alertClasses.contains(cls)
                            Button {
                                if on { alertClasses.remove(cls) } else { alertClasses.insert(cls) }
                            } label: {
                                Text(SoundClass.title(cls))
                                    .font(.system(size: 15, weight: on ? .bold : .semibold))
                                    .foregroundStyle(on ? Color.white : Theme.soft)
                                    .padding(.horizontal, 16)
                                    .frame(minHeight: 44)
                                    .background(on ? Theme.alertBg : Theme.raised, in: Capsule())
                                    .overlay(Capsule().stroke(on ? Theme.alertLine : Color.clear, lineWidth: 1.5))
                            }
                            .buttonStyle(.plain)
                            .accessibilityAddTraits(on ? .isSelected : [])
                        }
                    }
                    .padding(.vertical, 6)
                } header: {
                    Text("Room: what counts as an alert")
                } footer: {
                    Text("In learning mode Wren records what it would have alerted on, so you can check it before trusting it. Everything else is still logged on the graph.")
                }
                Section("Room") {
                    TextField("Name", text: $name)
                    VStack(alignment: .leading) {
                        Text("Default sensitivity: \(sensitivityWord(roomSensitivity))")
                        Slider(value: $roomSensitivity, in: 0...1, step: 0.05)
                    }
                }
            }

            Section {
                if let model {
                    LabeledContent("Model", value: model.version == 0 ? "Not trained yet (using general model)" : "Version \(model.version)")
                    LabeledContent("Tags", value: "\(model.labels.values.reduce(0, +))")
                    if model.reviewed > 0 {
                        LabeledContent("Reviewed correct", value: "\(model.reviewedCorrect) of \(model.reviewed)")
                    }
                    if let m = model.metrics {
                        if let r = m.alertRecall { LabeledContent("Real cries caught", value: percent(r)) }
                        if let p = m.alertPrecision { LabeledContent("Alerts that were real", value: percent(p)) }
                        if let n = m.nights { LabeledContent("Nights of tags", value: "\(n)") }
                        if let note = m.note { Text(note).font(.footnote).foregroundStyle(.secondary) }
                    }
                    if model.labelsNeeded > 0 {
                        Text("Tag \(model.labelsNeeded) more sound\(model.labelsNeeded == 1 ? "" : "s") to train the first model for this room.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                }
                Button {
                    training = true
                    Task {
                        await state.run {
                            let _: TrainResponse = try await HubClient.shared.call("POST", "rooms/\(room.id)/train")
                        }
                        await loadModel()
                        await state.refresh()
                        training = false
                    }
                } label: {
                    HStack {
                        Text("Train now")
                        if training {
                            Spacer()
                            ProgressView()
                        }
                    }
                }
                .disabled(training || (model?.labelsNeeded ?? 1) > 0)
                Button {
                    calibrating = true
                    Task {
                        await state.run {
                            let _: OKResponse = try await HubClient.shared.call("POST", "rooms/\(room.id)/calibrate")
                        }
                        try? await Task.sleep(for: .seconds(21))
                        await state.refresh()
                        calibrating = false
                    }
                } label: {
                    HStack {
                        Text(calibrating ? "Listening for 20 seconds…" : "Learn the sound machine now")
                        if calibrating {
                            Spacer()
                            ProgressView()
                        }
                    }
                }
                .disabled(calibrating || !current.online)
            } header: {
                Text("Learning")
            } footer: {
                Text("Wren learns the sound machine by itself within a few minutes. Use the button after changing the machine's sound or volume, with the room otherwise quiet. Training also runs by itself as tags come in.")
            }

            if isOwner {
                Section {
                    Button("Delete this room", role: .destructive) { confirmDelete = true }
                }
            }
            }
            .listRowBackground(Theme.card)
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("My alerts")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .onDisappear { Task { await save() } }
        .confirmationDialog("Delete \(room.name) and its history?", isPresented: $confirmDelete, titleVisibility: .visible) {
            Button("Delete", role: .destructive) {
                Task {
                    await state.run { let _: OKResponse = try await HubClient.shared.call("DELETE", "rooms/\(room.id)") }
                    await state.refresh()
                    dismiss()
                }
            }
        }
    }

    private func snoozeRow(_ p: AlertPrefs) -> some View {
        let until = Date(timeIntervalSince1970: p.snoozeUntil)
        return Menu {
            ForEach([15, 30, 60, 120], id: \.self) { minutes in
                Button("\(minutes) minutes") { snooze(minutes) }
            }
            if until > Date() { Button("Turn alerts back on") { snooze(0) } }
        } label: {
            HStack {
                Text("Snooze alerts")
                Spacer()
                Text(until > Date() ? "until \(until.formatted(date: .omitted, time: .shortened))" : "Off")
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func snooze(_ minutes: Int) {
        Task {
            await save()
            await state.run {
                prefs = try await HubClient.shared.call("POST", "rooms/\(room.id)/snooze", query: ["minutes": String(minutes)])
            }
        }
    }

    private func sensitivityWord(_ v: Double) -> String {
        switch v {
        case ..<0.25: return "Low"
        case ..<0.45: return "Medium-low"
        case ..<0.6: return "Medium"
        case ..<0.8: return "Medium-high"
        default: return "High"
        }
    }

    private func percent(_ v: Double) -> String { "\(Int((v * 100).rounded()))%" }

    private func load() async {
        name = room.name
        shadow = room.shadowMode
        alertClasses = Set(room.alertClasses)
        roomSensitivity = room.sensitivity
        await state.run { prefs = try await HubClient.shared.call("GET", "rooms/\(room.id)/prefs") }
        await loadModel()
    }

    private func loadModel() async {
        await state.run { model = try await HubClient.shared.call("GET", "rooms/\(room.id)/model") }
    }

    private func save() async {
        guard let p = prefs else { return }
        var body: [String: Any] = [
            "enabled": p.enabled, "min_duration_s": p.minDurationS, "tone": p.tone, "critical": p.critical,
            "realert_minutes": p.realertMinutes,
            "schedules": p.schedules.map { ["days": $0.days, "start": $0.start, "end": $0.end] as [String: Any] },
        ]
        if let s = p.sensitivity { body["sensitivity"] = s }
        await state.run {
            let _: AlertPrefs = try await HubClient.shared.call("PUT", "rooms/\(room.id)/prefs", body: body)
        }
        if isOwner {
            let trimmed = name.trimmingCharacters(in: .whitespaces)
            let roomBody: [String: Any] = ["name": trimmed.isEmpty ? room.name : trimmed, "shadow_mode": shadow,
                                           "alert_classes": SoundClass.all.filter { alertClasses.contains($0) },
                                           "sensitivity": roomSensitivity]
            await state.run {
                let _: Room = try await HubClient.shared.call("PATCH", "rooms/\(room.id)", body: roomBody)
            }
        }
        await state.refresh()
    }
}

/// One alert window: which days, from when to when.
struct ScheduleEditor: View {
    @Binding var schedule: Schedule
    private let dayNames = ["M", "T", "W", "T", "F", "S", "S"]

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                ForEach(0..<7, id: \.self) { d in
                    let on = schedule.days.contains(d)
                    Text(dayNames[d])
                        .font(.footnote.bold())
                        .frame(width: 30, height: 30)
                        .background(on ? Theme.teal : Theme.raised, in: Circle())
                        .foregroundStyle(on ? Theme.bg : Theme.text)
                        .onTapGesture {
                            if on { schedule.days.removeAll { $0 == d } } else { schedule.days = (schedule.days + [d]).sorted() }
                        }
                }
            }
            HStack {
                DatePicker("From", selection: time(\.start), displayedComponents: .hourAndMinute)
                DatePicker("to", selection: time(\.end), displayedComponents: .hourAndMinute)
            }
            .font(.footnote)
        }
        .padding(.vertical, 4)
    }

    /// Bridge "HH:mm" text to the time picker.
    private func time(_ key: WritableKeyPath<Schedule, String>) -> Binding<Date> {
        Binding(
            get: {
                let parts = schedule[keyPath: key].split(separator: ":").compactMap { Int($0) }
                var c = DateComponents()
                c.hour = parts.first ?? 0
                c.minute = parts.count > 1 ? parts[1] : 0
                return Calendar.current.date(from: c) ?? Date()
            },
            set: { date in
                let c = Calendar.current.dateComponents([.hour, .minute], from: date)
                schedule[keyPath: key] = String(format: "%02d:%02d", c.hour ?? 0, c.minute ?? 0)
            })
    }
}
