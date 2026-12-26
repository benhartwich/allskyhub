#!/bin/bash
# Android builds of the app on the hub's server (deploy/android/README.md), run as root.
#
#   allskyhub-android-build.sh [--force]   test build, by allskyhub-android-build.timer
#                                          every ten minutes when app/ changed on
#                                          origin/main: a release APK (arm64) signed with
#                                          the server's test key, published under /app/android/
#   allskyhub-android-build.sh --release   store build, by allskyhub-android-release.path
#                                          when the admin page asks: an App Bundle signed
#                                          with the hub's upload key, then sent to Google
#                                          Play's internal test track by the hub
#                                          (allskyhub-server play-upload). A request
#                                          whose first line is "app=bortle" builds the
#                                          bortle app (github.com/benhartwich/bortle-app)
#                                          the same way, with its own upload key;
#                                          "app=vinventory" the Expo app of the private
#                                          github.com/benhartwich/vinventory (cloned with
#                                          the hub's GitHub token);
#                                          "app=vinventory-test" its test APK: package
#                                          eu.vinventory.app.test, signed with a key of
#                                          this server, published for the hub's
#                                          /download/vinventory-test.apk, no upload
#                                          "app=currywursttest" the Flutter app of the
#                                          private github.com/benhartwich/currywursttest-app;
#                                          "app=wichtl-test" the test APK of the Flutter
#                                          app in app/ of the private
#                                          github.com/benhartwich/wichtl-app (no store)
#                                          "app=krok-test" the test APK of the Flutter
#                                          app in app/ of the private
#                                          github.com/benhartwich/krok (no store)
#                                          "app=plantaro-test" the test APK of the Flutter
#                                          app of the private
#                                          github.com/benhartwich/plantaro-app
#                                          "app=planetarino" the TV app (plain Gradle) in
#                                          android/ of the private
#                                          github.com/benhartwich/planetarino,
#                                          "app=planetarino-test" its test APK
#
# Flutter and Gradle run in a container (ghcr.io/cirruslabs/flutter; for the Expo app
# reactnativecommunity/react-native-android), limited in CPU and memory so the hub keeps
# its share. The Flutter SDK itself is FLUTTER_VERSION from Google's release archive,
# mounted over the image's: the image only gives JDK and Android SDK. dl.google.com does not answer HTTP/1.1 from here, so
# Google's Maven repository goes through maven-google-proxy.py.
set -euo pipefail

# The same Flutter as CI (.github/workflows/ci.yml) and Codemagic (codemagic.yaml), pinned
# by the archive's SHA-256 (releases_linux.json) like the images by digest. The image's
# own is 3.44.0 with Dart 3.12; bortle 0.7.0 needs Dart 3.13 (Benjamin, 2026-11-14).
FLUTTER_VERSION=3.47.9
FLUTTER_SHA256=25ed8c3c29d51a7353f2a944310b478af8214920639524b19c50a19e6c044c5a
FLUTTER_URL=https://storage.googleapis.com/flutter_infra_release/releases/stable/linux

main() {
    local BASE=${ALLSKYHUB_ANDROID_BASE:-/var/lib/allskyhub-android}
    # Everything root writes or trusts lives under BASE, which only root can change. The
    # hub's data folder is the hub's: whatever root finds there may be a symlink the hub
    # planted, so root only reads a request and the upload key there, the key as the hub.
    local KEYS=${ALLSKYHUB_ANDROID_KEYS:-$BASE/keys}
    local OUT=${ALLSKYHUB_ANDROID_OUT:-$BASE/android-test}
    local HUB_USER=${ALLSKYHUB_HUB_USER:-allskyhub-server}
    local REPO_URL=${ALLSKYHUB_REPO_URL:-https://github.com/benhartwich/allskyhub.git}
    # Pinned by digest (like the SHA-pinned actions): the build sees the test key, so a
    # changed image must not get there unreviewed. Update: docker pull the tag, put its
    # RepoDigest here. Flutter 3.44.0.
    local IMAGE=${ALLSKYHUB_FLUTTER_IMAGE:-ghcr.io/cirruslabs/flutter@sha256:46691e311715845de03a3ba4753a475476936805b29431b1f00f1816981033f8}
    local BRANCH=${ALLSKYHUB_ANDROID_BRANCH:-main}  # another only for trying a branch out
    local PROXY_HOST=172.17.0.1 PROXY_PORT=8471
    local HERE
    HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    local force=${1:-}
    # The hub only drops a request into SPOOL (its own folder). Root's answers (state, log,
    # latest.json, the App Bundles) go to RELEASE, which the hub can read but not change.
    local SPOOL=${ALLSKYHUB_RELEASE_SPOOL:-/var/lib/allskyhub-server/android-release}
    local RELEASE=${ALLSKYHUB_RELEASE_OUT:-$BASE/release}
    local STORE=${ALLSKYHUB_STORE_DIR:-/var/lib/allskyhub-server/store}
    local REPO=${ALLSKYHUB_DEPLOY_REPO:-/opt/allskyhub-server}
    local ENV_FILE=${ALLSKYHUB_ENV_FILE:-/etc/allskyhub-server/allskyhub-server.env}
    # Which app: allskyhub (app/ of this repository) or a further one the hub knows
    # (admin/stores.py OTHER_APPS), each with its clone, key, variables and answers.
    local app=allskyhub APP_DIR=app KEY_KIND=android_upload PREFIX=ALLSKYHUB
    local PACKAGE=org.allskyhub.app SRC=$BASE/src DEFINES=
    # flutter, or expo: React Native with expo prebuild and Gradle, in EXPO_IMAGE (pinned
    # like IMAGE; react-native-android v22.0: Node 22, JDK 17, Android SDK). Or gradle: a
    # plain Android project (Planetarino), in IMAGE for its JDK, Python and Android SDK.
    local KIND=flutter PRIVATE='' VARIANT=''
    local wanted=''
    local EXPO_IMAGE=${ALLSKYHUB_EXPO_IMAGE:-reactnativecommunity/react-native-android@sha256:e817ea1959719c97c05adbc55348ebe21d286cec2caed1f18ad3c4b88c08cbf7}

    install -d -m 755 "$BASE"
    mkdir -p "$BASE/maven-google"
    exec 9>"$BASE/.lock"
    if [[ $force == --release ]]; then
        # The spool belongs to the hub and is untrusted: only whether a request is there
        # counts. A test build may be running; wait for it.
        [[ -e $SPOOL/request || -L $SPOOL/request ]] || exit 0
        # Read as the hub, briefly; only one exact first line chooses the other app, and
        # only an exact line "version=x.y.z" asks for a version (admin/stores.py
        # request_android: the one iOS got automatically).
        local first request
        request=$(timeout 5 runuser -u "$HUB_USER" -- head -n 3 -- "$SPOOL/request" || true)
        runuser -u "$HUB_USER" -- rm -f -- "$SPOOL/request"
        first=${request%%$'\n'*}
        wanted=$(grep -m1 -xE 'version=[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}' <<<"$request" \
            | cut -d= -f2 || true)
        if [[ $first == app=bortle ]]; then
            app=bortle APP_DIR=. KEY_KIND=bortle_android_upload PREFIX=BORTLE
            PACKAGE=eu.bortle.app SRC=$BASE/src-bortle
            # Its Firebase identifiers (public; admin/stores.py fcm_defines): expanded by
            # the container's shell from --env-file, never pasted into the command.
            local f
            for f in PROJECT_ID SENDER_ID ANDROID_APP_ID ANDROID_API_KEY IOS_APP_ID IOS_API_KEY; do
                DEFINES+=" --dart-define=BORTLE_FCM_$f=\"\$BORTLE_FCM_$f\""
            done
            REPO_URL=${ALLSKYHUB_BORTLE_REPO_URL:-https://github.com/benhartwich/bortle-app.git}
            RELEASE=${ALLSKYHUB_BORTLE_RELEASE_OUT:-$BASE/release-bortle}
        elif [[ $first == app=vinventory || $first == app=vinventory-test ]]; then
            app=vinventory APP_DIR=apps/mobile KEY_KIND=vinventory_android_upload
            PREFIX=VINVENTORY_UPLOAD PACKAGE=eu.vinventory.app SRC=$BASE/src-vinventory
            KIND=expo PRIVATE=1
            REPO_URL=${ALLSKYHUB_VINVENTORY_REPO_URL:-https://github.com/benhartwich/vinventory.git}
            RELEASE=${ALLSKYHUB_VINVENTORY_RELEASE_OUT:-$BASE/release-vinventory}
            if [[ $first == app=vinventory-test ]]; then
                VARIANT=test PACKAGE=eu.vinventory.app.test RELEASE=$BASE/release-vinventory-test
            fi
        elif [[ $first == app=currywursttest ]]; then
            # Flutter at the root of a private repository, cloned with the token like
            # Vinventory's; its Gradle file signs from CURRYWURSTTEST_*.
            app=currywursttest APP_DIR=. KEY_KIND=currywursttest_android_upload
            PREFIX=CURRYWURSTTEST PACKAGE=com.currywursttest.app SRC=$BASE/src-currywursttest
            PRIVATE=1
            REPO_URL=${ALLSKYHUB_CURRYWURSTTEST_REPO_URL:-https://github.com/benhartwich/currywursttest-app.git}
            RELEASE=${ALLSKYHUB_CURRYWURSTTEST_RELEASE_OUT:-$BASE/release-currywursttest}
        elif [[ $first == app=wichtl-test ]]; then
            # Only a test APK (Benjamin, 2026-11-08: no store before 2027): Flutter in app/
            # of the private github.com/benhartwich/wichtl-app; its Gradle file signs from
            # WICHTL_* and takes the ".test" package from WICHTL_VARIANT.
            app=wichtl APP_DIR=app PREFIX=WICHTL PACKAGE=eu.webinx.wichtl.test
            SRC=$BASE/src-wichtl PRIVATE=1 VARIANT=test
            REPO_URL=${ALLSKYHUB_WICHTL_REPO_URL:-https://github.com/benhartwich/wichtl-app.git}
            RELEASE=$BASE/release-wichtl-test
        elif [[ $first == app=krok-test ]]; then
            # Only a test APK (Benjamin, 2026-11-22): the German learning app Krok, Flutter
            # in app/ of the private github.com/benhartwich/krok; its Gradle file signs from
            # KROK_* (package eu.webinx.krok, no store app beside it).
            app=krok APP_DIR=app PREFIX=KROK PACKAGE=eu.webinx.krok
            SRC=$BASE/src-krok PRIVATE=1 VARIANT=test
            REPO_URL=${ALLSKYHUB_KROK_REPO_URL:-https://github.com/benhartwich/krok.git}
            RELEASE=$BASE/release-krok-test
        elif [[ $first == app=plantaro-test ]]; then
            # For now only a test APK (Benjamin, 2026-12-26; the stores come later): the
            # garden app Plantaro, Flutter at the root of the private
            # github.com/benhartwich/plantaro-app; its Gradle file signs from PLANTARO_* and
            # takes the ".test" package from PLANTARO_VARIANT.
            app=plantaro APP_DIR=. PREFIX=PLANTARO PACKAGE=app.plantaro.test
            SRC=$BASE/src-plantaro PRIVATE=1 VARIANT=test
            REPO_URL=${ALLSKYHUB_PLANTARO_REPO_URL:-https://github.com/benhartwich/plantaro-app.git}
            RELEASE=$BASE/release-plantaro-test
        elif [[ $first == app=planetarino || $first == app=planetarino-test ]]; then
            # Planetarino for Fire TV and Google TV (Benjamin, 2026-12-23), a plain Gradle
            # project in android/ of the private github.com/benhartwich/planetarino; it signs
            # from PLANETARINO_* and takes the ".test" package from PLANETARINO_VARIANT.
            app=planetarino APP_DIR=android KEY_KIND=planetarino_android_upload
            PREFIX=PLANETARINO PACKAGE=org.planetarino.tv SRC=$BASE/src-planetarino
            KIND=gradle PRIVATE=1
            REPO_URL=${ALLSKYHUB_PLANETARINO_REPO_URL:-https://github.com/benhartwich/planetarino.git}
            RELEASE=${ALLSKYHUB_PLANETARINO_RELEASE_OUT:-$BASE/release-planetarino}
            if [[ $first == app=planetarino-test ]]; then
                VARIANT=test PACKAGE=org.planetarino.tv.test RELEASE=$BASE/release-planetarino-test
            fi
        fi
        install -d -m 755 "$RELEASE"
        rm -f -- "$RELEASE/log"
        exec >> "$RELEASE/log" 2>&1
        chmod 644 "$RELEASE/log"
        answer "$RELEASE" state running
        set -E  # the ERR trap also in functions
        trap 'answer "$RELEASE" state failed; echo "FEHLER beim Bauen."' ERR
        flock -w 10800 9
    else
        flock -n 9 || exit 0
    fi

    if [[ -n $PRIVATE ]]; then
        # A private repository, with the hub's read-only GitHub token (admin page,
        # Version): read as the hub, handed to git in its environment only (root's own
        # process), never on a command line or into .git/config.
        local token
        token=$(timeout 5 runuser -u "$HUB_USER" -- cat -- "$STORE/github.secret" 2>/dev/null || true)
        if [[ ! $token =~ ^(github_pat_|ghp_)[A-Za-z0-9_]{20,255}$ ]]; then
            echo 'FEHLER: Das Repository ist privat; erst auf der Admin-Seite ein GitHub-Token mit Lesezugriff darauf hinterlegen.'
            answer "$RELEASE" state failed
            return
        fi
        export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader
        GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$token" | base64 -w0)"
        export GIT_CONFIG_VALUE_0
        unset token
    fi
    # Security review 2026-11-04: the builds run third-party code (Gradle plugins, npm
    # scripts) in containers that see the checkout. They never see its .git (a tmpfs over
    # it, see below), and root's git here runs no hooks or fsmonitor all the same.
    src_git() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false -C "$SRC" "$@"; }
    if [[ ! -d $SRC/.git ]]; then
        git -c core.hooksPath=/dev/null clone --quiet "$REPO_URL" "$SRC"
    fi
    src_git fetch --quiet origin "$BRANCH"
    unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0
    local tree=
    if [[ $force != --release ]]; then
        tree=$(src_git rev-parse FETCH_HEAD:app)
        # No published build yet (also right after the move into BASE): build even if
        # app/ is unchanged.
        if [[ $force == "" && -f $OUT/latest.json && -f $BASE/last-tree &&
            $(cat "$BASE/last-tree") == "$tree" ]]; then
            exit 0
        fi
    fi
    src_git checkout --quiet --force --detach FETCH_HEAD
    src_git clean --quiet -fdx -- "$APP_DIR"
    local commit build version
    commit=$(src_git rev-parse --short=7 HEAD)
    build=$(src_git rev-list --count HEAD)
    if [[ $KIND == expo ]]; then
        version=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["expo"]["version"])' \
            "$SRC/$APP_DIR/app.json")
        [[ $version =~ ^[0-9]+(\.[0-9]+){0,2}$ ]] || version=
    elif [[ $KIND == gradle ]]; then
        version=$(sed -n 's/^version = "\([0-9.]*\)"$/\1/p' "$SRC/pyproject.toml")
    else
        version=$(sed -n 's/^version: *\([0-9.]*\).*/\1/p' "$SRC/$APP_DIR/pubspec.yaml")
    fi
    if [[ $force == --release && -z $VARIANT ]]; then
        store_version
    fi
    echo "$app: build $build ($version, $commit)"

    python3 "$HERE/maven-google-proxy.py" "$PROXY_HOST" "$PROXY_PORT" "$BASE/maven-google" &
    PROXY_PID=$!  # global: the EXIT trap runs after main() has returned
    trap 'kill "$PROXY_PID" 2>/dev/null || true; rm -rf "${KEY_TMP:-/nonexistent}"' EXIT

    [[ $KIND == flutter ]] && flutter_sdk "$BASE" "$app"

    if [[ $force == --release ]]; then
        release_build
        return
    fi
    move_test_key /var/lib/allskyhub-server/android-keys "$KEYS"
    test_key "$KEYS" "$IMAGE"

    sdk_retry docker run --rm --name allskyhub-android-build --cpus 6 --memory 8g \
        -v "$SRC:/work" --tmpfs /work/.git \
        -v "allskyhub-android-pub-cache-$app:/root/.pub-cache" \
        -v "allskyhub-android-gradle-$app:/root/.gradle" \
        -v "$HERE/maven-google.init.gradle:/root/.gradle/init.d/maven-google.gradle:ro" \
        -v "$HERE/gradle.properties:/root/.gradle/gradle.properties:ro" \
        -v "$KEYS/test.keystore:/keys/test.keystore:ro" \
        -v "$FLUTTER_SDK:/sdks/flutter" \
        --env-file "$KEYS/keystore.env" \
        -e ALLSKYHUB_KEYSTORE=/keys/test.keystore \
        -e ALLSKYHUB_CHANNEL=test \
        -e ALLSKYHUB_MAVEN_GOOGLE="http://$PROXY_HOST:$PROXY_PORT/" \
        -w /work/app "$IMAGE" \
        sh -c "flutter pub get && flutter build apk --release --target-platform android-arm64 \
            --build-number=$build --dart-define=ALLSKYHUB_CHANNEL=test \
            --dart-define=ALLSKYHUB_BUILD=$build"

    local apk=$SRC/app/build/app/outputs/flutter-apk/app-release.apk
    build_output "$apk"
    local name=allskyhub-test-$build.apk
    install -d -m 755 "$OUT"
    install -m 644 "$apk" "$OUT/$name"
    local size sha
    size=$(stat -c %s "$apk")
    sha=$(sha256sum "$apk" | cut -d' ' -f1)
    printf '{"build": %d, "version": "%s", "commit": "%s", "built_at": "%s", "size": %d, "sha256": "%s", "file": "%s"}\n' \
        "$build" "$version" "$commit" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$size" "$sha" "$name" \
        | answer_stdin "$OUT" latest.json
    # The three newest APKs stay, so a download that started before still finishes.
    # shellcheck disable=SC2012  # our own file names: no spaces or newlines
    ls -1t "$OUT"/allskyhub-test-*.apk | tail -n +4 | xargs -r rm -f
    echo "$tree" > "$BASE/last-tree"
    echo "Published $name ($size bytes)"
}

# The store build: an App Bundle signed with the hub's upload key (admin/stores.py keeps
# it as JSON with the PKCS#12 file in base64), handed to the hub for the upload to Play.
# Uses the variables of main(); the app's Gradle file reads <PREFIX>_KEYSTORE and the rest.
# FLUTTER_SDK: FLUTTER_VERSION for the app, unpacked from the checked archive once. One
# copy per app: a build writes into the SDK's cache (bin/cache), and one app's build must
# not plant code in another's (its upload key), like the per-app caches.
flutter_sdk() {  # flutter_sdk <base> <app>
    local top=$1/flutter
    local archive=$top/flutter_linux_$FLUTTER_VERSION-stable.tar.xz
    local dir=$top/$FLUTTER_VERSION-$2
    FLUTTER_SDK=$dir/flutter
    [[ -x $FLUTTER_SDK/bin/flutter ]] && return
    install -d -m 755 "$top"
    if [[ ! -f $archive ]]; then
        curl -fsSL --retry 3 -o "$archive.part" "$FLUTTER_URL/flutter_linux_$FLUTTER_VERSION-stable.tar.xz"
        mv "$archive.part" "$archive"
    fi
    if ! echo "$FLUTTER_SHA256  $archive" | sha256sum -c --quiet -; then
        rm -f "$archive"
        echo "Flutter $FLUTTER_VERSION: Prüfsumme stimmt nicht." >&2
        return 1
    fi
    rm -rf "$dir.part"
    install -d -m 755 "$dir.part"
    tar -xJf "$archive" -C "$dir.part" --no-same-owner
    rm -rf "$dir"
    mv "$dir.part" "$dir"
}

release_build() {
    KEY_TMP=$(mktemp -d)  # global for the EXIT trap
    chmod 700 "$KEY_TMP"
    if [[ -n $VARIANT ]]; then
        # The test APK: a key of this server (root only, in KEYS, like allskyhub's test
        # key), no Firebase (the test package is not registered there).
        variant_key
        cp -- "$KEYS/$app-test.p12" "$KEY_TMP/upload.p12"
        cp -- "$KEYS/$app-test.env" "$KEY_TMP/keystore.env"
    else
        if [[ ! -f $STORE/$KEY_KIND.secret ]]; then
            echo 'FEHLER: Kein Upload-Schlüssel, erst auf der Admin-Seite „Prüfen und einrichten“.'
            answer "$RELEASE" state failed
            return
        fi
        # Called plainly: in an `||` or `if` errexit and the ERR trap would be off inside.
        store_key
    fi
    signed_build
}

# A store build's version and build number (main's variables). Apple closed the
# repository's version, so iOS got the next patch automatically (admin/appstore.py
# choose_version); Google gets the same (Benjamin, 2026-12-02). Only above the
# repository's version: an older request never lowers it. A new version name needs a new
# version code even without a new commit: then the last one plus one.
store_version() {
    if [[ -n $wanted && $wanted != "$version" &&
        $(printf '%s\n%s\n' "$version" "$wanted" | sort -V | tail -n 1) == "$wanted" ]]; then
        version=$wanted
    fi
    local info last last_version last_commit
    info=$(python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print(int(d["build"]), d["version"] or "-", d["commit"] or "-")' "$RELEASE/latest.json" 2>/dev/null \
        || echo "0 - -")
    read -r last last_version last_commit <<<"$info"
    # Never at or below the last one, except the very same build again (same commit and
    # version: Google has it). A new commit after an automatic raise (537 -> 538) has a
    # commit count that may still be at or below the last number: then the last plus one.
    if [[ $last =~ ^[0-9]+$ ]] && ((build <= last)); then
        if [[ $commit == "$last_commit" && $version == "$last_version" ]]; then
            build=$last
        else
            build=$((last + 1))
        fi
    fi
}

# The hub's upload key (and the app's Firebase identifiers) into KEY_TMP.
store_key() {
    # Read as the hub: the key is the hub's, and a symlink there must not reach root's files.
    runuser -u "$HUB_USER" -- cat -- "$STORE/$KEY_KIND.secret" > "$KEY_TMP/secret.json"
    # A further app's Firebase identifiers, if the admin page has them (fcm_app_<app>.json).
    timeout 5 runuser -u "$HUB_USER" -- cat -- "$STORE/fcm_app_$app.json" \
        > "$KEY_TMP/fcm.json" 2>/dev/null || true
    # The Firebase names follow the app's key, as in its Codemagic group (stores.fcm_defines:
    # BORTLE_FCM_*, VINVENTORY_FCM_*), whatever its signing variables are called.
    python3 - "$KEY_TMP/secret.json" "$KEY_TMP" "$PREFIX" "$KEY_TMP/fcm.json" "${app^^}" <<'PY'
import base64, json, os, re, sys
key = json.load(open(sys.argv[1]))
prefix = sys.argv[3]
# It goes into an --env-file: a newline would add any variable (JAVA_TOOL_OPTIONS …).
if not re.fullmatch(r"[A-Za-z0-9+/=_-]{8,200}", str(key.get("password", ""))):
    sys.exit("upload key: unexpected password format")
os.umask(0o077)
with open(os.path.join(sys.argv[2], "upload.p12"), "wb") as f:
    f.write(base64.b64decode(key["p12"]))
with open(os.path.join(sys.argv[2], "keystore.env"), "w") as f:
    f.write("%s_KEYSTORE_PASSWORD=%s\n%s_KEY_ALIAS=upload\n" % (prefix, key["password"], prefix))
    f.write("%s_KEY_PASSWORD=%s\n" % (prefix, key["password"]))
    # The hub wrote these; only plain identifiers pass (admin/stores.py FCM_ID).
    try:
        fcm = json.load(open(sys.argv[4]))
    except (OSError, ValueError):
        fcm = {}
    fields = ("project_id", "sender_id", "android_app_id", "android_api_key",
              "ios_app_id", "ios_api_key")
    for name in fields if isinstance(fcm, dict) else ():
        value = fcm.get(name)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9:._-]{1,200}", value):
            f.write("%s_FCM_%s=%s\n" % (sys.argv[5], name.upper(), value))
PY
}

# A further app's test key, made once: test APKs update each other only when signed alike.
# Back up /var/lib/allskyhub-android/keys with the server.
variant_key() {
    [[ -f $KEYS/$app-test.p12 && -f $KEYS/$app-test.env ]] && return
    install -d -m 700 "$KEYS"
    local password
    password=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
    # The password through the environment, not on a command line (/proc/*/cmdline).
    KS_PASS=$password docker run --rm -e KS_PASS -v "$KEYS:/keys" "$EXPO_IMAGE" \
        keytool -genkeypair -noprompt \
        -keystore "/keys/$app-test.p12" -storetype PKCS12 -alias test -keyalg RSA \
        -keysize 4096 -validity 10000 -dname "CN=$app test builds" \
        -storepass:env KS_PASS -keypass:env KS_PASS
    chmod 600 "$KEYS/$app-test.p12"
    (umask 077; printf '%s_KEYSTORE_PASSWORD=%s\n%s_KEY_ALIAS=test\n%s_KEY_PASSWORD=%s\n' \
        "$PREFIX" "$password" "$PREFIX" "$PREFIX" "$password" > "$KEYS/$app-test.env")
    echo "Test key made: $KEYS/$app-test.p12"
}

# A build container, up to three times while its Android SDK packages (NDK, CMake) come
# broken from Google: the image has none, so each run loads them anew, and one cut
# download ended a release (2026-12-23). Any other failure counts at once.
sdk_retry() {  # sdk_retry <command> [argument …]
    local out try result
    out=$(mktemp)
    for try in 1 2 3; do
        result=0
        "$@" 2>&1 | tee "$out" || result=$?
        if ((result == 0 || try == 3)) ||
            ! grep -q 'An error occurred while preparing SDK package' "$out"; then
            break
        fi
        echo "Ein Android-SDK-Paket kam kaputt an; neuer Versuch ($((try + 1)) von 3) …"
        sleep "${ALLSKYHUB_SDK_RETRY_WAIT:-30}"
    done
    rm -f -- "$out"
    return "$result"
}

# Gradle with the key in KEY_TMP: an App Bundle for the store, or the test APK.
signed_build() {
    # React Native's build needs more than Flutter's: a fresh one was killed at 8 and 12 GB
    # (2026-10-29: Gradle, Kotlin daemon, R8 and clang for every core the container saw).
    # 16 GB, four cores visible, two Gradle workers, Kotlin in Gradle's own process, the
    # two phone ABIs: 12–17 minutes in trials here.
    local limits=(--cpus 6 --memory 8g)
    [[ $KIND == expo ]] && limits=(--cpus 4 --cpuset-cpus 0-3 --memory 16g)
    local run=(sdk_retry docker run --rm --name allskyhub-android-release "${limits[@]}"
        -v "$SRC:/work" --tmpfs /work/.git
        # Caches per app: one app's build must not plant code in another's (its upload key).
        -v "allskyhub-android-gradle-$app:/root/.gradle"
        -v "$HERE/maven-google.init.gradle:/root/.gradle/init.d/maven-google.gradle:ro"
        -v "$HERE/gradle.properties:/root/.gradle/gradle.properties:ro"
        -v "$KEY_TMP/upload.p12:/keys/upload.p12:ro"
        --env-file "$KEY_TMP/keystore.env"
        -e "${PREFIX}_KEYSTORE=/keys/upload.p12"
        -e ALLSKYHUB_MAVEN_GOOGLE="http://$PROXY_HOST:$PROXY_PORT/")
    local aab task=bundleRelease
    [[ -n $VARIANT ]] && task=assembleRelease
    if [[ $KIND == expo ]]; then
        # The workspace root installs (npm workspaces), the app's native project is made
        # fresh by expo prebuild; its config plugin signs from <PREFIX>_* and takes the
        # version code from VINVENTORY_VERSION_CODE and the version name from
        # VINVENTORY_VERSION_NAME (store_version: the hub's automatic one, else app.json's).
        # The image points GRADLE_USER_HOME elsewhere; back to /root/.gradle, where the
        # cache volume, the Maven proxy's init script and gradle.properties are.
        "${run[@]}" -v "allskyhub-android-npm-$app:/root/.npm" -e CI=1 -e GRADLE_USER_HOME=/root/.gradle \
            -e EXPO_NO_GIT_STATUS=1 \
            -e "VINVENTORY_VERSION_CODE=$build" -e "VINVENTORY_VERSION_NAME=$version" \
            -e "VINVENTORY_VARIANT=$VARIANT" \
            -w /work "$EXPO_IMAGE" \
            sh -c "npm ci --no-audit --no-fund && cd $APP_DIR \
                && npx expo prebuild --platform android --clean --no-install \
                && cd android && ./gradlew --no-daemon --max-workers=2 \
                    -Pkotlin.compiler.execution.strategy=in-process \
                    -PreactNativeArchitectures=arm64-v8a,armeabi-v7a $task"
        aab=$SRC/$APP_DIR/android/app/build/outputs/bundle/release/app-release.aab
    elif [[ $KIND == gradle ]]; then
        # The page with the shows first; their recordings are not in the repository but on
        # this server, and only read.
        "${run[@]}" -v "${ALLSKYHUB_PLANETARINO_MEDIA:-/srv/allskyhub-img/planetarium}:/media-in:ro" \
            -e "PLANETARINO_VARIANT=$VARIANT" -e "PLANETARINO_BUILD=$build" \
            -w /work "$IMAGE" \
            sh -c "python3 tools/tv.py build/tv /media-in \
                && cd $APP_DIR && ./gradlew --no-daemon --max-workers=2 $task"
        aab=$SRC/$APP_DIR/app/build/outputs/bundle/release/app-release.aab
    elif [[ -n $VARIANT ]]; then
        # A Flutter test APK, like allskyhub's: arm64, the build number and the channel
        # for the app's own update notice (<PREFIX>_BUILD, <PREFIX>_CHANNEL).
        "${run[@]}" -v "allskyhub-android-pub-cache-$app:/root/.pub-cache" \
            -v "$FLUTTER_SDK:/sdks/flutter" \
            -e "${PREFIX}_VARIANT=$VARIANT" -w "/work/$APP_DIR" "$IMAGE" \
            sh -c "flutter pub get && flutter build apk --release --target-platform android-arm64 \
                --build-number=$build --dart-define=${PREFIX}_BUILD=$build \
                --dart-define=${PREFIX}_CHANNEL=$VARIANT"
    else
        "${run[@]}" -v "allskyhub-android-pub-cache-$app:/root/.pub-cache" \
            -v "$FLUTTER_SDK:/sdks/flutter" \
            -w "/work/$APP_DIR" "$IMAGE" \
            sh -c "flutter pub get && flutter build appbundle --release --build-number=$build${version:+ --build-name=$version}$DEFINES"
        aab=$SRC/$APP_DIR/build/app/outputs/bundle/release/app-release.aab
    fi
    rm -rf "$KEY_TMP"
    if [[ -n $VARIANT && $KIND == expo ]]; then
        publish_variant "$SRC/$APP_DIR/android/app/build/outputs/apk/release/app-release.apk"
        return
    elif [[ -n $VARIANT && $KIND == gradle ]]; then
        publish_variant "$SRC/$APP_DIR/app/build/outputs/apk/release/app-release.apk"
        return
    elif [[ -n $VARIANT ]]; then
        publish_variant "$SRC/$APP_DIR/build/app/outputs/flutter-apk/app-release.apk"
        return
    fi

    local name=$app-$build.aab
    build_output "$aab"
    install -m 644 "$aab" "$RELEASE/$name"
    printf '{"build": %d, "version": "%s", "commit": "%s", "built_at": "%s", "size": %d, "file": "%s"}\n' \
        "$build" "$version" "$commit" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(stat -c %s "$aab")" "$name" \
        | answer_stdin "$RELEASE" latest.json
    # shellcheck disable=SC2012  # our own file names: no spaces or newlines
    ls -1t "$RELEASE/$app"-*.aab | tail -n +4 | xargs -r rm -f
    echo "$name gebaut ($(stat -c %s "$aab") Bytes). Hochladen zu Google Play …"

    trap - ERR
    local result=0
    sudo -u "$HUB_USER" bash -c \
        'set -a; . "$1"; exec "$2/.venv/bin/allskyhub-server" play-upload --package "$4" "$3"' \
        _ "$ENV_FILE" "$REPO" "$RELEASE/$name" "$PACKAGE" || result=$?
    case $result in
        0) answer "$RELEASE" state ok ;;
        3) answer "$RELEASE" state built ;;  # the first upload goes by hand
        *) answer "$RELEASE" state failed ;;
    esac
}

# The test APK into RELEASE (release-<app>-test), where the hub reads it; no upload.
publish_variant() {  # publish_variant <apk>
    local apk=$1 name=$app-test-$build.apk size sha
    build_output "$apk"
    size=$(stat -c %s "$apk")
    sha=$(sha256sum "$apk" | cut -d' ' -f1)
    install -m 644 "$apk" "$RELEASE/$name"
    printf '{"build": %d, "version": "%s", "commit": "%s", "built_at": "%s", "size": %d, "sha256": "%s", "file": "%s"}\n' \
        "$build" "$version" "$commit" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$size" "$sha" "$name" \
        | answer_stdin "$RELEASE" latest.json
    # shellcheck disable=SC2012  # our own file names: no spaces or newlines
    ls -1t "$RELEASE/$app"-test-*.apk | tail -n +4 | xargs -r rm -f
    trap - ERR
    answer "$RELEASE" state ok
    echo "$name gebaut ($size Bytes)."
}

# What a build left is copied by root and published: only a plain file, never a link the
# container made (to /etc/shadow, say).
build_output() {
    if [[ ! -f $1 || -L $1 ]]; then
        echo "FEHLER: $1 fehlt oder ist kein normales File."
        return 1
    fi
}

answer() {  # answer <root-owned dir> <file> <text>: replaced atomically, readable by all
    printf '%s\n' "$3" | answer_stdin "$1" "$2"
}

answer_stdin() {  # answer_stdin <root-owned dir> <file>
    local tmp
    tmp=$(mktemp "$1/.$2.XXXXXX")
    cat > "$tmp"
    chmod 644 "$tmp"
    mv -f -- "$tmp" "$1/$2"
}

# Until 2026-10 the test key lay in the hub's data folder. It moves once, and only when that
# folder and both files are root's own, not symlinks: a replacement the hub put there is
# left alone and a new key is made.
move_test_key() {  # move_test_key <old> <new>
    local old=$1 new=$2 f
    [[ -e $new/test.keystore ]] && return
    [[ -d $old && ! -L $old && $(stat -c %u "$old") == 0 ]] || return 0
    for f in test.keystore keystore.env; do
        [[ -f $old/$f && ! -L $old/$f && $(stat -c %u "$old/$f") == 0 ]] || return 0
    done
    install -d -m 700 "$new"
    for f in test.keystore keystore.env; do
        cp -P -- "$old/$f" "$new/$f"
        if [[ -L $new/$f || ! -f $new/$f ]]; then  # swapped while copying
            rm -f -- "$new/test.keystore" "$new/keystore.env"
            return 0
        fi
        chmod 600 "$new/$f"
    done
    rm -rf -- "$old"
    echo "Test key moved to $new"
}

# The test key, made once: test builds update each other only when signed alike. Root
# only, in BASE: back up /var/lib/allskyhub-android/keys with the server.
test_key() {
    local keys=$1 image=$2
    [[ -f $keys/test.keystore && -f $keys/keystore.env ]] && return
    install -d -m 700 "$keys"
    local password
    password=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
    KS_PASS=$password docker run --rm -e KS_PASS -v "$keys:/keys" "$image" \
        keytool -genkeypair -noprompt \
        -keystore /keys/test.keystore -storetype PKCS12 -alias test -keyalg RSA -keysize 4096 \
        -validity 10000 -dname "CN=allskyhub test builds" \
        -storepass:env KS_PASS -keypass:env KS_PASS
    chmod 600 "$keys/test.keystore"
    (umask 077; printf 'ALLSKYHUB_KEYSTORE_PASSWORD=%s\nALLSKYHUB_KEY_ALIAS=test\nALLSKYHUB_KEY_PASSWORD=%s\n' \
        "$password" "$password" > "$keys/keystore.env")
}

main "$@"
