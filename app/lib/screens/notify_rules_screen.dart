// Roadmap N12: notification rules of one's own: the list and the form for one rule.

import 'dart:async';

import 'package:flutter/material.dart';

import '../api/hub_client.dart';
import '../api/notify_rules.dart';
import '../design.dart';
import '../l10n.dart';
import '../platform/push.dart';

String _describe(Object e) => e is HubException
    ? (e.statusCode == 404
          ? tr(
              'Der Hub kennt eigene Regeln noch nicht, oder die Regel gibt es nicht mehr.',
              'The hub does not know rules of your own yet, or the rule is gone.',
            )
          : e.message)
    : tr('Der Hub ist nicht erreichbar.', 'The hub cannot be reached.');

Future<bool> _sureToDelete(BuildContext context) async =>
    await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(tr('Regel löschen?', 'Delete the rule?')),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: Text(tr('Abbrechen', 'Cancel')),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: Text(tr('Löschen', 'Delete')),
          ),
        ],
      ),
    ) ??
    false;

class NotifyRulesScreen extends StatefulWidget {
  const NotifyRulesScreen({super.key, required this.client});

  final HubClient client;

  @override
  State<NotifyRulesScreen> createState() => _NotifyRulesScreenState();
}

class _NotifyRulesScreenState extends State<NotifyRulesScreen> {
  NotifyRules? _found;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final found = await widget.client.notifyRules();
      if (mounted) {
        setState(() {
          _found = found;
          _error = null;
        });
      }
    } on Exception catch (e) {
      if (mounted) setState(() => _error = _describe(e));
    }
  }

  Future<void> _switch(NotifyRule rule, bool on) async {
    try {
      await widget.client.switchNotifyRule(rule.id, on);
    } on Exception catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(
          context,
        ).showSnackBar(SnackBar(content: Text(_describe(e))));
      }
    }
    await _load();
  }

  Future<void> _delete(NotifyRule rule) async {
    if (!await _sureToDelete(context)) return;
    try {
      await widget.client.deleteNotifyRule(rule.id);
    } on Exception catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(
          context,
        ).showSnackBar(SnackBar(content: Text(_describe(e))));
      }
    }
    await _load();
  }

  Future<void> _open([NotifyRule? rule]) async {
    final found = _found;
    if (found == null) return;
    final changed = await Navigator.of(context).push<bool>(
      MaterialPageRoute(
        builder: (_) =>
            NotifyRuleScreen(client: widget.client, options: found, rule: rule),
      ),
    );
    if (changed ?? false) await _load();
  }

  @override
  Widget build(BuildContext context) {
    final found = _found;
    final names = {
      for (final (id, name) in found?.cameras ?? const []) id: name,
    };
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(title: Text(tr('Eigene Regeln', 'Rules of your own'))),
      floatingActionButton:
          found != null &&
              found.cameras.isNotEmpty &&
              found.rules.length < found.maxRules
          ? FloatingActionButton.extended(
              key: const Key('rule-add'),
              onPressed: _open,
              icon: const Icon(Icons.add),
              label: Text(tr('Neue Regel', 'New rule')),
            )
          : null,
      body: RefreshIndicator(
        onRefresh: _load,
        child: ListView(
          padding: const EdgeInsets.fromLTRB(16, 16, 16, 96),
          children: [
            if (_error != null)
              Text(_error!, style: TextStyle(color: theme.colorScheme.error))
            else if (found == null)
              const Center(child: CircularProgressIndicator())
            else if (found.cameras.isEmpty && found.rules.isEmpty)
              Text(
                tr(
                  'Regeln gehören zu einer Kamera. Sobald du eine gekoppelt hast oder '
                      'jemand eine mit dir teilt, geht es hier los.',
                  'Rules belong to a camera. As soon as you have paired one, or someone '
                      'shares one with you, you can start here.',
                ),
              )
            else ...[
              Text(
                tr(
                  'Lass dich benachrichtigen, wenn genau dein Wunschhimmel kommt. Jede '
                      'Regel meldet sich höchstens einmal pro Nacht.',
                  'Be told when exactly the sky you want is coming. Each rule speaks at '
                      'most once a night.',
                ),
              ),
              const SizedBox(height: 12),
              for (final rule in found.rules)
                Card(
                  child: ListTile(
                    key: ValueKey('rule-${rule.id}'),
                    title: Text(rule.name),
                    subtitle: Text(
                      [
                        if (found.cameras.length > 1 ||
                            !names.containsKey(rule.camera))
                          names[rule.camera] ??
                              tr(
                                'Kamera nicht mehr geteilt',
                                'Camera no longer shared',
                              ),
                        rule.sentence,
                        if (rule.problem case final problem?)
                          '${tr('Eigene Adresse', 'Own address')}: $problem',
                      ].join('\n'),
                    ),
                    // A rule whose camera is gone never speaks: only delete it, or
                    // give it another camera.
                    trailing: names.containsKey(rule.camera)
                        ? Switch(
                            value: rule.enabled,
                            onChanged: (on) => _switch(rule, on),
                          )
                        : IconButton(
                            key: ValueKey('rule-delete-${rule.id}'),
                            tooltip: tr('Löschen', 'Delete'),
                            icon: const Icon(Icons.delete_outline),
                            onPressed: () => _delete(rule),
                          ),
                    onTap: found.cameras.isEmpty ? null : () => _open(rule),
                  ),
                ),
              if (found.rules.length >= found.maxRules)
                Padding(
                  padding: const EdgeInsets.only(top: 12),
                  child: Text(
                    tr(
                      'Mehr als ${found.maxRules} Regeln gehen nicht.',
                      'More than ${found.maxRules} rules are not possible.',
                    ),
                    style: theme.textTheme.bodySmall,
                  ),
                ),
            ],
          ],
        ),
      ),
    );
  }
}

/// The form for one rule; pops `true` when something was saved or deleted.
class NotifyRuleScreen extends StatefulWidget {
  const NotifyRuleScreen({
    super.key,
    required this.client,
    required this.options,
    this.rule,
  });

  final HubClient client;
  final NotifyRules options;
  final NotifyRule? rule;

  @override
  State<NotifyRuleScreen> createState() => _NotifyRuleScreenState();
}

class _NotifyRuleScreenState extends State<NotifyRuleScreen> {
  late RuleSpec _spec;
  late String _camera;
  late bool _push;
  late bool _mail;
  late String _format;
  late final TextEditingController _name;
  late final TextEditingController _webhook;
  RulePreview? _preview;
  String? _error;
  bool _busy = false;
  Timer? _later;
  int _asked = 0;

  /// The object stays chosen while its condition is off.
  late String _object;

  @override
  void initState() {
    super.initState();
    final rule = widget.rule;
    final (name, spec) = widget.options.presets.first;
    _spec = rule?.spec ?? spec;
    _name = TextEditingController(text: rule?.name ?? name);
    final own = widget.options.cameras.map((c) => c.$1);
    _camera = own.contains(rule?.camera) ? rule!.camera : own.first;
    _push = rule?.byPush ?? widget.options.pushAvailable;
    _mail = rule?.byMail ?? !widget.options.pushAvailable;
    _webhook = TextEditingController(text: rule?.webhook ?? '');
    _format = rule?.webhookFormat ?? 'text';
    _object = _spec.object ?? 'M42';
    _refresh();
  }

  @override
  void dispose() {
    _later?.cancel();
    _name.dispose();
    _webhook.dispose();
    super.dispose();
  }

  void _set(RuleSpec spec) {
    setState(() => _spec = spec);
    _later?.cancel();
    _later = Timer(const Duration(milliseconds: 400), _refresh);
  }

  Future<void> _refresh() async {
    if (_spec.isEmpty) {
      setState(() => _preview = null);
      return;
    }
    final asked = ++_asked;
    try {
      final preview = await widget.client.previewNotifyRule(_camera, _spec);
      if (mounted && asked == _asked) setState(() => _preview = preview);
    } on Exception {
      // Without the look back the form works all the same.
    }
  }

  void _preset(String name, RuleSpec spec) {
    _name.text = name;
    _object = spec.object ?? _object;
    _set(spec);
  }

  Future<void> _do(Future<void> Function() act, {bool leave = true}) async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await act();
      if (leave && mounted) Navigator.of(context).pop(true);
    } on Exception catch (e) {
      if (mounted) setState(() => _error = _describe(e));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _save() => _do(() async {
    await widget.client.saveNotifyRule({
      'name': _name.text,
      'camera': _camera,
      'spec': _spec.toJson(),
      'by_push': _push,
      'by_mail': _mail,
      'webhook': _webhook.text.trim(),
      'webhook_format': _format,
    }, id: widget.rule?.id);
    // This phone gets the messages only once it is registered (asks for permission).
    if (_push) unawaited(pushService.register(widget.client));
  });

  Future<void> _test() => _do(leave: false, () async {
    final messenger = ScaffoldMessenger.of(context);
    final rule = await widget.client.testNotifyRule(widget.rule!.id);
    messenger.showSnackBar(
      SnackBar(
        content: Text(
          rule.problem ?? tr('Testnachricht verschickt.', 'Test message sent.'),
        ),
      ),
    );
  });

  Future<void> _delete() async {
    if (await _sureToDelete(context)) {
      await _do(() => widget.client.deleteNotifyRule(widget.rule!.id));
    }
  }

  Widget _slider({
    required Key key,
    required String label,
    required double value,
    required double min,
    required double max,
    required double step,
    required ValueChanged<double> onChanged,
  }) => Column(
    crossAxisAlignment: CrossAxisAlignment.start,
    children: [
      Text(label),
      Slider(
        key: key,
        value: value.clamp(min, max),
        min: min,
        max: max,
        divisions: ((max - min) / step).round(),
        label: label,
        onChanged: onChanged,
      ),
    ],
  );

  Widget _condition(Key key, String title, bool on, ValueChanged<bool> set) =>
      SwitchListTile(
        key: key,
        contentPadding: EdgeInsets.zero,
        title: Text(title),
        value: on,
        onChanged: set,
      );

  Widget _looksBack(ThemeData theme) {
    final preview = _preview;
    if (_spec.isEmpty) {
      return Text(
        tr(
          'Wähle mindestens eine Bedingung.',
          'Choose at least one condition.',
        ),
        style: TextStyle(color: theme.colorScheme.error),
      );
    }
    if (preview == null) return const SizedBox.shrink();
    final colors = {
      'fits': Sky.aurora,
      'clear': Sky.accent.withValues(alpha: .55),
      'cloudy': Sky.accent.withValues(alpha: .14),
    };
    final states = {
      'fits': tr('Regel trifft zu', 'rule fits'),
      'clear': tr('klar, trifft nicht zu', 'clear, does not fit'),
      'cloudy': tr('bewölkt', 'cloudy'),
    };
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          preview.sentence,
          key: const Key('rule-sentence'),
          style: theme.textTheme.titleMedium,
        ),
        if (preview.nights.isNotEmpty) ...[
          const SizedBox(height: 16),
          Text(
            tr(
              '${preview.fitted} der letzten ${preview.nights.length} Nächte',
              '${preview.fitted} of the last ${preview.nights.length} nights',
            ),
            key: const Key('rule-nights'),
            style: theme.textTheme.titleSmall,
          ),
          const SizedBox(height: 8),
          ExcludeSemantics(
            child: GridView.count(
              crossAxisCount: 15,
              mainAxisSpacing: 4,
              crossAxisSpacing: 4,
              shrinkWrap: true,
              physics: const NeverScrollableScrollPhysics(),
              children: [
                for (final (day, state) in preview.nights)
                  Tooltip(
                    message: '$day ${states[state] ?? '–'}',
                    child: DecoratedBox(
                      decoration: BoxDecoration(
                        color: colors[state],
                        borderRadius: BorderRadius.circular(4),
                        border: colors[state] == null
                            ? Border.all(color: theme.dividerColor)
                            : null,
                      ),
                    ),
                  ),
              ],
            ),
          ),
          const SizedBox(height: 8),
          Wrap(
            spacing: 12,
            children: [
              for (final MapEntry(:key, :value) in states.entries)
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Container(
                      width: 10,
                      height: 10,
                      margin: const EdgeInsets.only(right: 6),
                      color: colors[key],
                    ),
                    Text(value, style: theme.textTheme.bodySmall),
                  ],
                ),
            ],
          ),
          Text(
            tr(
              'Nach dem, was die Kamera gemessen hat.',
              'By what the camera measured.',
            ),
            style: theme.textTheme.bodySmall,
          ),
        ],
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final spec = _spec;
    final options = widget.options;
    return Scaffold(
      appBar: AppBar(
        title: Text(
          widget.rule == null
              ? tr('Neue Regel', 'New rule')
              : tr('Regel ändern', 'Change the rule'),
        ),
        actions: [
          if (widget.rule != null)
            IconButton(
              key: const Key('rule-delete'),
              tooltip: tr('Löschen', 'Delete'),
              icon: const Icon(Icons.delete_outline),
              onPressed: _busy ? null : _delete,
            ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (widget.rule == null) ...[
            Wrap(
              spacing: 8,
              children: [
                for (final (name, preset) in options.presets)
                  ActionChip(
                    label: Text(name),
                    onPressed: () => _preset(name, preset),
                  ),
              ],
            ),
            const SizedBox(height: 8),
          ],
          TextField(
            key: const Key('rule-name'),
            controller: _name,
            maxLength: 60,
            decoration: InputDecoration(labelText: tr('Name', 'Name')),
          ),
          if (options.cameras.length > 1)
            DropdownButtonFormField<String>(
              key: const Key('rule-camera'),
              initialValue: _camera,
              isExpanded: true,
              decoration: InputDecoration(labelText: tr('Kamera', 'Camera')),
              items: [
                for (final (id, name) in options.cameras)
                  DropdownMenuItem(value: id, child: Text(name)),
              ],
              onChanged: (id) {
                if (id == null) return;
                _camera = id;
                _set(_spec);
              },
            ),
          const SizedBox(height: 16),
          RadioGroup<bool>(
            groupValue: spec.evening,
            onChanged: (evening) => _set(spec.copyWith(evening: evening)),
            child: Column(
              children: [
                RadioListTile<bool>(
                  key: const Key('rule-evening'),
                  contentPadding: EdgeInsets.zero,
                  value: true,
                  title: Text(tr('Abends vorher', 'In the evening before')),
                  subtitle: Text(tr('nach der Vorhersage', 'by the forecast')),
                ),
                RadioListTile<bool>(
                  key: const Key('rule-now'),
                  contentPadding: EdgeInsets.zero,
                  value: false,
                  title: Text(tr('Sofort', 'At once')),
                  subtitle: Text(
                    tr(
                      'wenn die Kamera es etwa 20 Minuten lang so misst',
                      'when the camera has measured it for about 20 minutes',
                    ),
                  ),
                ),
              ],
            ),
          ),
          const Divider(),
          _condition(
            const Key('rule-clear'),
            tr('Klarer Himmel', 'Clear sky'),
            spec.clear,
            (on) => _set(spec.copyWith(clear: on)),
          ),
          if (spec.clear && spec.evening)
            _slider(
              key: const Key('rule-hours'),
              label: tr(
                'mindestens ${spec.hours} Std. am Stück',
                'at least ${spec.hours} h in a row',
              ),
              value: spec.hours.toDouble(),
              min: 1,
              max: 10,
              step: 1,
              onChanged: (v) => _set(spec.copyWith(hours: v.round())),
            ),
          _condition(
            const Key('rule-moon'),
            tr('Kein heller Mond', 'No bright moon'),
            spec.noMoon,
            (on) => _set(spec.copyWith(noMoon: on)),
          ),
          _condition(
            const Key('rule-object'),
            tr('Ein Objekt steht hoch genug', 'An object is high enough'),
            spec.object != null,
            (on) => _set(spec.copyWith(object: () => on ? _object : null)),
          ),
          if (spec.object != null) ...[
            DropdownButtonFormField<String>(
              key: const Key('rule-object-key'),
              initialValue: spec.object,
              isExpanded: true,
              decoration: InputDecoration(labelText: tr('Objekt', 'Object')),
              items: [
                for (final (key, label) in options.objects)
                  DropdownMenuItem(value: key, child: Text(label)),
              ],
              onChanged: (key) {
                if (key == null) return;
                _object = key;
                _set(spec.copyWith(object: () => key));
              },
            ),
            const SizedBox(height: 12),
            _slider(
              key: const Key('rule-altitude'),
              label: tr(
                'mindestens ${spec.altitude}° hoch',
                'at least ${spec.altitude}° high',
              ),
              value: spec.altitude.toDouble(),
              min: 15,
              max: 85,
              step: 5,
              onChanged: (v) => _set(spec.copyWith(altitude: v.round())),
            ),
          ],
          if (!spec.evening) ...[
            _condition(
              const Key('rule-dark'),
              tr('Dunkler Himmel, gemessen', 'Dark sky, measured'),
              spec.sqm != null,
              (on) => _set(spec.copyWith(sqm: () => on ? 21 : null)),
            ),
            if (spec.sqm case final sqm?)
              _slider(
                key: const Key('rule-sqm'),
                label: tr(
                  'dunkler als ${decimal(sqm, 1)} mag',
                  'darker than ${decimal(sqm, 1)} mag',
                ),
                value: sqm,
                min: 18,
                max: 22,
                step: .1,
                onChanged: (v) =>
                    _set(spec.copyWith(sqm: () => (v * 10).round() / 10)),
              ),
          ],
          const Divider(),
          const SizedBox(height: 8),
          _looksBack(theme),
          const SizedBox(height: 8),
          const Divider(),
          if (options.pushAvailable)
            _condition(
              const Key('rule-push'),
              tr('Mitteilung aufs Handy', 'Notification on the phone'),
              _push,
              (on) => setState(() => _push = on),
            ),
          if (options.mailAvailable)
            _condition(
              const Key('rule-mail'),
              tr('E-Mail', 'E-mail'),
              _mail,
              (on) => setState(() => _mail = on),
            ),
          ExpansionTile(
            key: const Key('rule-own'),
            tilePadding: EdgeInsets.zero,
            initiallyExpanded: _webhook.text.isNotEmpty,
            title: Text(
              tr('Eigene Adresse (Webhook)', 'Own address (webhook)'),
            ),
            subtitle: Text(
              tr(
                'z. B. für ntfy oder Home Assistant',
                'e.g. for ntfy or Home Assistant',
              ),
            ),
            children: [
              TextField(
                key: const Key('rule-webhook'),
                controller: _webhook,
                keyboardType: TextInputType.url,
                autocorrect: false,
                decoration: const InputDecoration(
                  hintText: 'https://ntfy.sh/…',
                ),
              ),
              const SizedBox(height: 8),
              SegmentedButton<String>(
                segments: [
                  ButtonSegment(
                    value: 'text',
                    label: Text(tr('Text (ntfy)', 'Text (ntfy)')),
                  ),
                  const ButtonSegment(value: 'json', label: Text('JSON')),
                ],
                selected: {_format},
                onSelectionChanged: (s) => setState(() => _format = s.first),
              ),
              const SizedBox(height: 12),
            ],
          ),
          if (_error != null)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Text(
                _error!,
                key: const Key('rule-error'),
                style: TextStyle(color: theme.colorScheme.error),
              ),
            ),
          const SizedBox(height: 8),
          FilledButton(
            key: const Key('rule-save'),
            onPressed: _busy || spec.isEmpty ? null : _save,
            child: Text(tr('Speichern', 'Save')),
          ),
          if (widget.rule != null) ...[
            const SizedBox(height: 8),
            OutlinedButton(
              key: const Key('rule-test'),
              onPressed: _busy ? null : _test,
              child: Text(
                tr('Gespeicherte Regel testen', 'Test the saved rule'),
              ),
            ),
          ],
          const SizedBox(height: 16),
          Text(
            tr(
              'Abend-Regeln zählen nur Stunden, in denen es astronomisch dunkel ist; rund '
                  'um Mittsommer schweigen sie deshalb vielerorts.',
              'Evening rules only count hours of astronomical darkness, so around '
                  'midsummer they stay silent in many places.',
            ),
            style: theme.textTheme.bodySmall,
          ),
        ],
      ),
    );
  }
}
