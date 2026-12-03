import SwiftUI
import TicoCore
import WidgetKit

/// The 4×2 launcher: up to four companies, each a link to `tico://open?company=<id>`.
struct LauncherWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "team.tico.launcher", provider: LauncherProvider()) { entry in
            LauncherView(entry: entry)
                .containerBackground(widgetBackground, for: .widget)
        }
        .configurationDisplayName("Companies")
        .description("Open any of your first four companies.")
        .supportedFamilies([.systemMedium])
    }
}

struct LauncherProvider: TimelineProvider {
    func placeholder(in context: Context) -> CompaniesEntry {
        CompaniesEntry(date: .now, companies: [
            SnapshotEntry(id: "c1", name: "Acme", initial: "A", signedOut: false, order: 0),
            SnapshotEntry(id: "c2", name: "Globex", initial: "G", signedOut: false, order: 1),
        ].map(CompanyEntity.init))
    }

    func getSnapshot(in context: Context, completion: @escaping (CompaniesEntry) -> Void) {
        let companies = SharedContainer.readSnapshot().map(CompanyEntity.init)
        completion(companies.isEmpty && context.isPreview ? placeholder(in: context) : CompaniesEntry(date: .now, companies: companies))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<CompaniesEntry>) -> Void) {
        let entry = CompaniesEntry(date: .now, companies: SharedContainer.readSnapshot().map(CompanyEntity.init))
        completion(Timeline(entries: [entry], policy: .never))
    }
}

struct LauncherView: View {
    let entry: CompaniesEntry

    var body: some View {
        if entry.companies.isEmpty {
            Link(destination: URL(string: "tico://open")!) {
                VStack(spacing: 6) {
                    Image(systemName: "plus.circle.fill").font(.title)
                    Text("Add a company in Tico").font(.footnote)
                }
                .foregroundStyle(.white)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        } else {
            HStack(alignment: .top, spacing: 8) {
                ForEach(entry.companies.prefix(4)) { company in
                    Link(destination: companyURL(company.id)) {
                        VStack(spacing: 6) {
                            WidgetMark(company: company, size: 52)
                            Text(company.name)
                                .font(.caption2.weight(.medium))
                                .foregroundStyle(.white)
                                .lineLimit(1)
                            if company.signedOut {
                                Text("Sign in").font(.system(size: 9)).foregroundStyle(.white.opacity(0.6))
                            }
                        }
                        .frame(maxWidth: .infinity)
                    }
                }
                ForEach(0 ..< max(0, 4 - entry.companies.count), id: \.self) { _ in
                    Color.clear.frame(maxWidth: .infinity)
                }
            }
            .frame(maxHeight: .infinity)
        }
    }
}
