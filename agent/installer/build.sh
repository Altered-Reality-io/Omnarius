#!/usr/bin/env bash
# Build the agent exe and wrap it in an MSI. Needs: dotnet SDK, msitools (wixl).
#   installer/build.sh <profile> [x64|x86]
#     profile = a name in agent/profiles/ (omnarius), or the path to your own .env file:
#     keep your organisation's profile outside the repo.
#   x86 = the 32-bit package for 32-bit Windows (e.g. Windows 7); dist/<exe>-<ver>-x86.msi
set -euo pipefail
profile=${1:-}
if [[ -n "$profile" && -f "$profile" ]]; then
    profile_file=$(realpath "$profile")   # before the cd below
else
    profile_file=""
fi
cd "$(dirname "$0")/.."
arch=${2:-x64}
case "$arch" in
    x64) wix_arch=x64; pf=ProgramFiles64Folder; win64=yes; cond="1"; suffix="" ;;
    x86) wix_arch=x86; pf=ProgramFilesFolder; win64=no; cond="NOT VersionNT64"; suffix="-x86" ;;
    *) echo "arch must be x64 or x86" >&2; exit 2 ;;
esac
if [[ -z "$profile_file" && -n "$profile" && -f "profiles/$profile.env" ]]; then
    profile_file="$PWD/profiles/$profile.env"
fi
if [[ -z "$profile_file" ]]; then
    echo "usage: installer/build.sh <profile|path/to/profile.env> [x64|x86]   (built in: $(cd profiles && ls *.env | sed 's/\.env$//' | xargs))" >&2
    exit 2
fi
profile=$(basename "$profile_file" .env)
# shellcheck disable=SC1090
source "$profile_file"
version=$(sed -n 's:.*<Version>\(.*\)</Version>.*:\1:p' HelpdeskAgent.csproj)
out="bin/$profile"
msi="dist/$AGENT_EXE-$version$suffix.msi"
rm -rf "$out" obj
dotnet build -c Release -nologo -v quiet -o "$out" \
    -p:AssemblyName="$AGENT_EXE" -p:Product="$AGENT_PRODUCT" -p:Company="$AGENT_COMPANY" \
    -p:AgentService="$AGENT_SERVICE" -p:AgentOrgDir="$AGENT_ORG_DIR"
mkdir -p dist
wixl -a "$wix_arch" -o "$msi" \
    -D ProgramFilesDir="$pf" -D Win64="$win64" -D ArchCondition="$cond" \
    -D Version="$version" -D BinDir="$out" -D ExeName="$AGENT_EXE" -D ServiceName="$AGENT_SERVICE" \
    -D ProductName="$AGENT_PRODUCT" -D Manufacturer="$AGENT_COMPANY" -D OrgDir="$AGENT_ORG_DIR" \
    -D UpgradeCode="$AGENT_UPGRADE_CODE" -D ExeComponent="$AGENT_EXE_COMPONENT" \
    -D ConfigComponent="$AGENT_CONFIG_COMPONENT" -D ServerUrlComponent="$AGENT_SERVERURL_COMPONENT" \
    -D EnrollKeyComponent="$AGENT_ENROLLKEY_COMPONENT" \
    installer/agent.wxs
# wixl has no Secure="yes": add the settings to SecureCustomProperties by hand, so
# SERVERURL / ENROLLMENTKEY reach the install even when it is not run as an admin
# (GPO-assigned or elevated-by-policy installs); ESET and psexec run as SYSTEM anyway.
secure=$(msiinfo export "$msi" Property | awk -F'\t' '$1 == "SecureCustomProperties" {print $2}')
msibuild "$msi" -q "UPDATE \`Property\` SET \`Value\` = '${secure:+$secure;}SERVERURL;ENROLLMENTKEY' WHERE \`Property\` = 'SecureCustomProperties'"
echo "$msi"
