#!/bin/zsh
# Sign and ship the native apps. Run from Terminal on the Mac you are logged in to:
# code signing needs the unlocked login keychain, which SSH sessions cannot use.
#
#   clients/apple/release.sh mac         build the signed Mac app and install it in ~/Applications
#   clients/apple/release.sh testflight  archive the iPhone/iPad app and upload it for internal TestFlight testers
set -euo pipefail
cd "${0:A:h}/../.."

project=clients/apple/MailKit.xcodeproj
build=$(sed -nE 's/.*CURRENT_PROJECT_VERSION = ([0-9]+);.*/\1/p' $project/project.pbxproj | head -1)
python3 scripts/check-apple.py

case "${1:-}" in
mac)
  xcodebuild -project $project -scheme MailKit -configuration Release \
    -destination 'platform=macOS,arch=arm64' -derivedDataPath build/apple-macos-release \
    -allowProvisioningUpdates build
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
testflight)
  archive=build/MailKit-$build.xcarchive
  xcodebuild -project $project -scheme MailKit -configuration Release \
    -destination 'generic/platform=iOS' -derivedDataPath build/apple-device \
    -archivePath $archive -allowProvisioningUpdates archive
  upload=build/ExportOptions-build$build-upload.plist
  cp clients/apple/ExportOptions.plist $upload
  plutil -replace destination -string upload $upload
  plutil -replace testFlightInternalTestingOnly -bool true $upload
  xcodebuild -exportArchive -archivePath $archive -exportPath build/testflight-$build \
    -exportOptionsPlist $upload -allowProvisioningUpdates
  print "Uploaded build $build. After Apple finishes processing, install it from TestFlight."
  ;;
*)
  print -u2 "usage: clients/apple/release.sh mac|testflight"; exit 2
  ;;
esac
