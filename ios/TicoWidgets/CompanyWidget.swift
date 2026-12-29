import AppIntents
import SwiftUI
import TicoCore
import WidgetKit

/// The 2×2 widget for one company, chosen with Edit Widget. A signed-out company shows a quiet "Sign in".
struct CompanyWidget: Widget {
    var body: some WidgetConfiguration {
        AppIntentConfiguration(kind: "team.tico.company", intent: SelectCompanyIntent.self, provider: CompanyProvider()) { entry in
            CompanyWidgetView(entry: entry)
                .containerBackground(widgetBackground, for: .widget)
        }
        .configurationDisplayName("Company")
        .description("Open one company.")
        .supportedFamilies([.systemSmall])
    }
}

struct SelectCompanyIntent: WidgetConfigurationIntent {
    static let title: LocalizedStringResource = "Choose Company"
    static let description = IntentDescription("The company this widget opens.")

    @Parameter(title: "Company")
    var company: CompanyEntity?

    init() {}
}

struct CompanyWidgetEntry: TimelineEntry {
    let date: Date
    let company: CompanyEntity?
}

struct CompanyProvider: AppIntentTimelineProvider {
    func placeholder(in context: Context) -> CompanyWidgetEntry {
        CompanyWidgetEntry(date: .now, company: CompanyEntity(SnapshotEntry(id: "c1", name: "Acme", initial: "A", signedOut: false, order: 0)))
    }

    func snapshot(for configuration: SelectCompanyIntent, in context: Context) async -> CompanyWidgetEntry {
        entry(for: configuration) ?? placeholder(in: context)
    }

    func timeline(for configuration: SelectCompanyIntent, in context: Context) async -> Timeline<CompanyWidgetEntry> {
        Timeline(entries: [entry(for: configuration) ?? CompanyWidgetEntry(date: .now, company: nil)], policy: .never)
    }

    /// The chosen company as it is now: renamed, signed in or out, or gone (then the widget asks to be set up again).
    private func entry(for configuration: SelectCompanyIntent) -> CompanyWidgetEntry? {
        let all = SharedContainer.readSnapshot()
        guard let chosen = configuration.company?.id ?? all.first?.id else { return nil }
        return CompanyWidgetEntry(date: .now, company: all.first { $0.id == chosen }.map(CompanyEntity.init))
    }
}

struct CompanyWidgetView: View {
    let entry: CompanyWidgetEntry

    var body: some View {
        if let company = entry.company {
            VStack(alignment: .leading, spacing: 8) {
                WidgetMark(company: company, size: 48)
                Spacer(minLength: 0)
                Text(company.name)
                    .font(.headline)
                    .foregroundStyle(.white)
                    .lineLimit(2)
                if company.signedOut {
                    Label("Sign in", systemImage: "person.crop.circle")
                        .font(.caption2)
                        .foregroundStyle(.white.opacity(0.65))
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
            .widgetURL(companyURL(company.id))
        } else {
            VStack(spacing: 6) {
                Image(systemName: "building.2").font(.title2)
                Text("Choose a company").font(.caption)
            }
            .foregroundStyle(.white.opacity(0.8))
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .widgetURL(URL(string: "tico://open?company=")!)
        }
    }
}
