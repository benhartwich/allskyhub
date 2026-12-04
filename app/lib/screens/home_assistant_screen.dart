// Roadmap R3: a read-only key for the Home Assistant integration
// (github.com/benhartwich/allskyhub-homeassistant, installed with HACS).

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../api/hub_client.dart';
import '../l10n.dart';

class HomeAssistantScreen extends StatefulWidget {
  const HomeAssistantScreen({
    super.key,
    required this.client,
    required this.camera,
  });

  final HubClient client;
  final Camera camera;

  @override
  State<HomeAssistantScreen> createState() => _HomeAssistantScreenState();
}

class _HomeAssistantScreenState extends State<HomeAssistantScreen> {
  String? _key;
  bool _busy = false;
  String? _error;

  Future<void> _create() async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final key = await widget.client.homeAssistantKey(widget.camera.id);
      if (mounted) setState(() => _key = key);
    } on Exception {
      if (mounted) {
        setState(
          () => _error = tr(
            'Das hat nicht geklappt. Bitte später noch einmal versuchen.',
            'That did not work. Please try again later.',
          ),
        );
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _remove() async {
    final messenger = ScaffoldMessenger.of(context);
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await widget.client.removeHomeAssistantKey(widget.camera.id);
      if (!mounted) return;
      setState(() => _key = null);
      messenger.showSnackBar(
        SnackBar(
          content: Text(
            tr(
              'Schlüssel entfernt. Home Assistant liest diese Kamera nicht mehr.',
              'Key removed. Home Assistant no longer reads this camera.',
            ),
          ),
        ),
      );
    } on Exception {
      if (mounted) {
        setState(
          () => _error = tr(
            'Das hat nicht geklappt. Bitte später noch einmal versuchen.',
            'That did not work. Please try again later.',
          ),
        );
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _copy(String text) async {
    final messenger = ScaffoldMessenger.of(context);
    await Clipboard.setData(ClipboardData(text: text));
    messenger.showSnackBar(SnackBar(content: Text(tr('Kopiert.', 'Copied.'))));
  }

  Widget _value(String label, String value, Key key) => ListTile(
    contentPadding: EdgeInsets.zero,
    title: Text(label),
    subtitle: SelectableText(value, key: key),
    trailing: IconButton(
      tooltip: tr('Kopieren', 'Copy'),
      icon: const Icon(Icons.copy),
      onPressed: () => _copy(value),
    ),
  );

  @override
  Widget build(BuildContext context) {
    final key = _key;
    return Scaffold(
      appBar: AppBar(
        title: Text(
          tr('Für Home Assistant verwenden', 'Use for Home Assistant'),
        ),
      ),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          Text(
            tr(
              'Mit der allskyhub-Integration zeigt Home Assistant das Livebild, '
                  'Keogramm und Sternspuren der letzten Nacht, Bewölkung, '
                  'Himmelshelligkeit, Sterne, Transparenz und Regen dieser Kamera. '
                  'Der Schlüssel kann nur lesen und nichts an der Kamera ändern.',
              'With the allskyhub integration, Home Assistant shows this '
                  'camera\'s live image, last night\'s keogram and star trails, '
                  'cloud cover, sky brightness, stars, transparency and rain. '
                  'The key can only read and cannot change anything on the camera.',
            ),
          ),
          const SizedBox(height: 16),
          if (key == null) ...[
            Text(
              tr(
                'Ein neuer Schlüssel ersetzt den bisherigen für Home Assistant; '
                    'das Widget behält seinen.',
                'A new key replaces the previous one for Home Assistant; the '
                    'widget keeps its own.',
              ),
              style: Theme.of(context).textTheme.bodySmall,
            ),
            const SizedBox(height: 16),
            FilledButton.icon(
              key: const Key('ha-create'),
              icon: const Icon(Icons.key),
              label: Text(tr('Schlüssel erzeugen', 'Create key')),
              onPressed: _busy ? null : _create,
            ),
          ] else ...[
            _value('Hub', widget.client.baseUrl, const Key('ha-hub')),
            _value(tr('Schlüssel', 'Key'), key, const Key('ha-key')),
            const SizedBox(height: 8),
            Text(
              tr(
                'In Home Assistant: Einstellungen → Geräte & Dienste → '
                    'Integration hinzufügen → allskyhub, dann Hub und Schlüssel '
                    'eintragen.',
                'In Home Assistant: Settings → Devices & services → Add '
                    'integration → allskyhub, then enter hub and key.',
              ),
            ),
          ],
          const SizedBox(height: 16),
          OutlinedButton.icon(
            key: const Key('ha-remove'),
            icon: const Icon(Icons.key_off),
            label: Text(tr('Schlüssel entfernen', 'Remove key')),
            onPressed: _busy ? null : _remove,
          ),
          if (_error != null) ...[
            const SizedBox(height: 16),
            Text(
              _error!,
              style: TextStyle(color: Theme.of(context).colorScheme.error),
            ),
          ],
          const SizedBox(height: 24),
          Text(
            tr(
              'Die Integration installierst du über HACS: '
                  'github.com/benhartwich/allskyhub-homeassistant',
              'Install the integration with HACS: '
                  'github.com/benhartwich/allskyhub-homeassistant',
            ),
            style: Theme.of(context).textTheme.bodySmall,
          ),
        ],
      ),
    );
  }
}
