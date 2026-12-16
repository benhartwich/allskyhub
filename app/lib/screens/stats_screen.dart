import 'package:flutter/material.dart';
import 'package:url_launcher/url_launcher.dart';

import '../api/hub_client.dart';
import '../l10n.dart';

/// Roadmap C7: clear nights, sky brightness and detections per month, like the web page.
class StatsScreen extends StatefulWidget {
  const StatsScreen({
    super.key,
    required this.client,
    required this.camera,
    this.open = _browser,
  });

  final HubClient client;
  final Camera camera;

  /// Opens the year in review; tests look at the address instead.
  final Future<void> Function(Uri) open;

  static Future<void> _browser(Uri uri) async {
    await launchUrl(uri, mode: LaunchMode.inAppBrowserView);
  }

  @override
  State<StatsScreen> createState() => _StatsScreenState();
}

class _StatsScreenState extends State<StatsScreen> {
  YearStats? _stats;
  String? _error;
  var _opening = false;

  @override
  void initState() {
    super.initState();
    _load(0);
  }

  Future<void> _load(int year) async {
    try {
      final stats = await widget.client.stats(widget.camera.id, year: year);
      if (mounted) {
        setState(() {
          _stats = stats;
          _error = null;
        });
      }
    } on Exception catch (e) {
      if (mounted) {
        setState(
          () => _error = e is HubException
              ? e.message
              : tr(
                  'Keine Verbindung zum Hub. Bitte später noch einmal versuchen.',
                  'No connection to the hub. Please try again later.',
                ),
        );
      }
    }
  }

  Future<void> _review(int year) async {
    setState(() => _opening = true);
    try {
      await widget.open(
        await widget.client.yearReviewLink(widget.camera.id, year),
      );
    } on Exception catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              e is HubException
                  ? e.message
                  : tr(
                      'Keine Verbindung zum Hub. Bitte später noch einmal versuchen.',
                      'No connection to the hub. Please try again later.',
                    ),
            ),
          ),
        );
      }
    } finally {
      if (mounted) setState(() => _opening = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final stats = _stats;
    return Scaffold(
      appBar: AppBar(title: Text(tr('Statistik', 'Statistics'))),
      body: stats == null
          ? Center(
              child: _error == null
                  ? const CircularProgressIndicator()
                  : Text(_error!),
            )
          : _body(context, stats),
    );
  }

  Widget _body(BuildContext context, YearStats stats) {
    final theme = Theme.of(context);
    final years = {...stats.years, stats.year}.toList()..sort((a, b) => b - a);
    final total = stats.total;
    final maxHours = stats.months
        .map((m) => m.clearHours + m.estimatedHours)
        .fold(0.0, (a, b) => a > b ? a : b);
    final estimated = total.estimatedNights > 0 || total.unjudgedNights > 0;
    return ListView(
      padding: const EdgeInsets.all(16),
      children: [
        if (years.length > 1)
          Wrap(
            spacing: 8,
            children: [
              for (final y in years)
                ChoiceChip(
                  label: Text('$y'),
                  selected: y == stats.year,
                  onSelected: (_) => _load(y),
                ),
            ],
          ),
        if (total.nights == 0 && !estimated)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 24),
            child: Text(
              tr(
                'Für ${stats.year} gibt es noch keine Messungen.',
                'There are no measurements for ${stats.year} yet.',
              ),
              key: const Key('stats-empty'),
              textAlign: TextAlign.center,
            ),
          )
        else ...[
          if (stats.reviewYear case final year?) ...[
            const SizedBox(height: 8),
            FilledButton.icon(
              key: const Key('year-review'),
              onPressed: _opening ? null : () => _review(year),
              icon: const Icon(Icons.auto_awesome),
              label: Text(tr('Mein Allsky-Jahr $year', 'My allsky year $year')),
            ),
          ],
          const SizedBox(height: 8),
          Wrap(
            spacing: 8,
            runSpacing: 8,
            children: [
              _Figure(
                tr('Klare Nächte', 'Clear nights'),
                tr(
                  '${total.clearNights} von ${total.nights}',
                  '${total.clearNights} of ${total.nights}',
                ),
              ),
              _Figure(
                tr('Klare Stunden', 'Clear hours'),
                total.clearHours.toStringAsFixed(0),
              ),
              if (total.estimatedNights > 0)
                _Figure(
                  tr('Klare Stunden, geschätzt', 'Clear hours, estimated'),
                  '+ ${total.estimatedHours.toStringAsFixed(0)}',
                ),
              if (total.bestSqm case final sqm?)
                _Figure(
                  tr('Dunkelster Himmel', 'Darkest sky'),
                  '${sqm.toStringAsFixed(2)} mag',
                ),
              _Figure(tr('Meteore', 'Meteors'), '${total.meteors}'),
              if (total.aurora > 0)
                _Figure(tr('Polarlicht', 'Aurora'), '${total.aurora}'),
              if (total.storms > 0)
                _Figure(tr('Gewitter', 'Thunderstorms'), '${total.storms}'),
            ],
          ),
          const SizedBox(height: 24),
          Text(
            tr('Klare Stunden pro Monat', 'Clear hours per month'),
            style: theme.textTheme.titleMedium,
          ),
          const SizedBox(height: 12),
          SizedBox(
            height: 140,
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                for (final m in stats.months)
                  Expanded(
                    child: Column(
                      mainAxisAlignment: MainAxisAlignment.end,
                      children: [
                        Flexible(
                          child: FractionallySizedBox(
                            heightFactor: maxHours > 0
                                ? (m.clearHours + m.estimatedHours) / maxHours
                                : 0,
                            // The estimated part on top, paler (SPEC §6.7).
                            child: Column(
                              children: [
                                if (m.estimatedHours > 0)
                                  Expanded(
                                    flex: (m.estimatedHours * 100).ceil(),
                                    child: Container(
                                      margin: const EdgeInsets.symmetric(
                                        horizontal: 2,
                                      ),
                                      color: theme.colorScheme.primary
                                          .withValues(alpha: 0.35),
                                    ),
                                  ),
                                if (m.clearHours > 0)
                                  Expanded(
                                    flex: (m.clearHours * 100).ceil(),
                                    child: Container(
                                      margin: const EdgeInsets.symmetric(
                                        horizontal: 2,
                                      ),
                                      color: theme.colorScheme.primary,
                                    ),
                                  ),
                              ],
                            ),
                          ),
                        ),
                        const SizedBox(height: 4),
                        Text(m.label, style: theme.textTheme.labelSmall),
                      ],
                    ),
                  ),
              ],
            ),
          ),
          if (estimated) ...[
            const SizedBox(height: 8),
            Text(
              tr(
                'Heller Teil: geschätzt. Für Nächte ohne Messwerte schätzt die '
                    'Kamera die klaren Stunden aus den Sternen im Zeitraffer.',
                'Paler part: estimated. For nights without measurements the '
                    'camera estimates the clear hours from the stars in the '
                    'timelapse.',
              ),
              style: theme.textTheme.bodySmall,
            ),
          ],
          const SizedBox(height: 24),
          Text(tr('Monate', 'Months'), style: theme.textTheme.titleMedium),
          SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            child: DataTable(
              columnSpacing: 20,
              columns: [
                DataColumn(label: Text(tr('Monat', 'Month'))),
                DataColumn(label: Text(tr('Klar', 'Clear')), numeric: true),
                DataColumn(label: Text(tr('Stunden', 'Hours')), numeric: true),
                if (estimated)
                  DataColumn(
                    label: Text(tr('geschätzt', 'estimated')),
                    numeric: true,
                  ),
                const DataColumn(label: Text('SQM'), numeric: true),
                DataColumn(
                  label: Text(tr('Meteore', 'Meteors')),
                  numeric: true,
                ),
              ],
              rows: [
                for (final m in stats.months)
                  if (m.nights > 0 ||
                      m.estimatedNights > 0 ||
                      m.unjudgedNights > 0)
                    DataRow(
                      cells: [
                        DataCell(Text(m.label)),
                        // A month without measured nights: no figure, not a zero.
                        DataCell(
                          Text(
                            m.nights > 0 ? '${m.clearNights}/${m.nights}' : '–',
                          ),
                        ),
                        DataCell(
                          Text(
                            m.nights > 0
                                ? m.clearHours.toStringAsFixed(1)
                                : '–',
                          ),
                        ),
                        if (estimated)
                          DataCell(
                            Text(
                              m.estimatedNights > 0
                                  ? m.estimatedHours.toStringAsFixed(1)
                                  : m.unjudgedNights > 0
                                  ? tr('keine Angabe', 'no data')
                                  : '–',
                            ),
                          ),
                        DataCell(Text(m.bestSqm?.toStringAsFixed(2) ?? '–')),
                        DataCell(Text('${m.meteors}')),
                      ],
                    ),
              ],
            ),
          ),
          if (stats.sqmTrendText.isNotEmpty) ...[
            const SizedBox(height: 24),
            Text(
              tr(
                'Himmelshelligkeit über die Jahre',
                'Sky brightness over the years',
              ),
              style: theme.textTheme.titleMedium,
            ),
            const SizedBox(height: 6),
            Text(stats.sqmTrendText, key: const Key('sqm-trend')),
            if (stats.sqmMonths.isNotEmpty)
              Text(
                '${tr('Zuletzt', 'Latest')} ${stats.sqmMonths.last.label}: '
                '${stats.sqmMonths.last.sqm.toStringAsFixed(2)} mag/″²',
                style: theme.textTheme.bodySmall,
              ),
          ],
          if (stats.showers.isNotEmpty) ...[
            const SizedBox(height: 24),
            Text(
              tr('Meteorströme', 'Meteor showers'),
              style: theme.textTheme.titleMedium,
            ),
            for (final MapEntry(:key, :value) in stats.showers.entries)
              ListTile(
                contentPadding: EdgeInsets.zero,
                dense: true,
                title: Text(key),
                trailing: Text('$value'),
              ),
          ],
        ],
      ],
    );
  }
}

class _Figure extends StatelessWidget {
  const _Figure(this.label, this.value);

  final String label;
  final String value;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Card(
      margin: EdgeInsets.zero,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(label, style: theme.textTheme.bodySmall),
            Text(value, style: theme.textTheme.titleMedium),
          ],
        ),
      ),
    );
  }
}
