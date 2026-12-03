#!/bin/zsh
# Sign and ship the native apps. Works from Terminal on the Mac or over SSH: over SSH
# the login keychain is locked, so the script asks for the Mac login password first.
#
#   clients/apple/release.sh mac         build the signed Mac app and install it in ~/Applications
#   clients/apple/release.sh testflight  archive the iPhone/iPad app and upload it for internal TestFlight testers
#   clients/apple/release.sh upload      upload the existing archive again
#
# Apple sign-in uses the App Store Connect API key from the asc CLI (~/.asc/config.json) when
# there is one, so an expired Xcode account login does not block provisioning or uploads.
set -euo pipefail
cd "${0:A:h}/../.."

project=clients/apple/MailKit.xcodeproj
build=$(sed -nE 's/.*CURRENT_PROJECT_VERSION = ([0-9]+);.*/\1/p' $project/project.pbxproj | head -1)
python3 scripts/check-apple.py

apple_auth=()
if [[ -f ~/.asc/config.json ]]; then
  apple_auth=(${(f)"$(python3 -c '
import json, os
d = json.load(open(os.path.expanduser("~/.asc/config.json")))
if d.get("private_key_path") and d.get("key_id") and d.get("issuer_id"):
    print("-authenticationKeyPath", os.path.expanduser(d["private_key_path"]), "-authenticationKeyID", d["key_id"],
          "-authenticationKeyIssuerID", d["issuer_id"], sep="\n")
')"})
fi

# Make sure codesign can reach the signing key before spending minutes on a build.
keychain=~/Library/Keychains/login.keychain-db
probe=$(mktemp -d)/probe
cp /usr/bin/true $probe
if ! codesign --force --sign "Apple Development" --timestamp=none $probe 2>/dev/null; then
  print "Unlocking the login keychain for signing (enter the Mac login password for $USER)."
  security unlock-keychain $keychain
  if ! codesign --force --sign "Apple Development" --timestamp=none $probe 2>/dev/null; then
    # The key's access list does not yet allow Apple's command-line tools; approve them once.
    print "Allowing codesign to use the signing keys (enter the same password again)."
    read -rs "password?Password: "; print
    security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$password" $keychain >/dev/null
    unset password
    codesign --force --sign "Apple Development" --timestamp=none $probe ||
      { print -u2 "codesign still cannot use the signing key; open Keychain Access and check the Apple Development certificate."; exit 1; }
  fi
fi

case "${1:-}" in
mac)
  xcodebuild -project $project -scheme MailKit -configuration Release \
    -destination 'platform=macOS,arch=arm64' -derivedDataPath build/apple-macos-release \
    -allowProvisioningUpdates $apple_auth build
  app=build/apple-macos-release/Build/Products/Release/MailKit.app
  codesign --verify --strict "$app"
  osascript -e 'tell application id "org.zermo.mailkit" to quit' 2>/dev/null || true
  staged=$(mktemp -d)/MailKit.app
  ditto "$app" "$staged"
  [[ -d ~/Applications/MailKit.app ]] && mv ~/Applications/MailKit.app "$(mktemp -d)/MailKit-previous.app"
  mv "$staged" ~/Applications/MailKit.app
  open ~/Applications/MailKit.app
  print "Installed MailKit build $build in ~/Applications."
  ;;
testflight|upload)
  # TestFlight needs an app record for the iOS bundle ID; the upload cannot create one.
  # (org.zermo.mailkit belonged to a deleted app record, and Apple never reuses those.)
  if (( $+commands[asc] )) && listing=$(asc apps list --bundle-id org.zermo.mailkit.ios --output json 2>/dev/null) &&
     [[ $(print -r -- $listing | python3 -c 'import json, sys; print(len(json.load(sys.stdin).get("data", [])))') == 0 ]]; then
    print -u2 "App Store Connect has no app for org.zermo.mailkit.ios yet. Create it first (App Store Connect > Apps > +,"
    print -u2 "or: asc web apps create --name \"MailKit by Zermo\" --bundle-id org.zermo.mailkit.ios --sku org.zermo.mailkit.ios), then run this again."
    exit 1
  fi
  archive=build/MailKit-$build.xcarchive
  if [[ $1 == testflight ]]; then
    xcodebuild -project $project -scheme MailKit -configuration Release \
      -destination 'generic/platform=iOS' -derivedDataPath build/apple-device \
      -archivePath $archive -allowProvisioningUpdates $apple_auth archive
  fi
  [[ -d $archive ]] || { print -u2 "No archive for build $build; run: clients/apple/release.sh testflight"; exit 1; }
  upload=build/ExportOptions-build$build-upload.plist
  cp clients/apple/ExportOptions.plist $upload
  plutil -replace destination -string upload $upload
  plutil -replace testFlightInternalTestingOnly -bool true $upload
  xcodebuild -exportArchive -archivePath $archive -exportPath build/testflight-$build \
    -exportOptionsPlist $upload -allowProvisioningUpdates $apple_auth
  print "Uploaded build $build. After Apple finishes processing, install it from TestFlight."
  ;;
*)
  print -u2 "usage: clients/apple/release.sh mac|testflight|upload"; exit 2
  ;;
esac
