#!/usr/bin/env python3
"""
VMware version scraper

Collects the latest ESX, vCenter Server and VMware Tools versions from public
sources and writes them to a JSON file and an HTML dashboard. endoflife.date says
which release is the latest; Broadcom's release notes confirm it and give the build.
"""

import requests
import json
import html as html_lib
import os
import re
import time
from datetime import datetime
from pathlib import Path
import sys
from typing import Dict, Optional, List
import logging
from urllib.parse import urlparse

TECHDOCS_HOST = "techdocs.broadcom.com"
TECHDOCS_DELAY = 10  # seconds between requests

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

class VMwareVersionScraper:
    def __init__(self, output_path: str = "vmware-versions.json", 
                 web_page_path: str = "vmware-versions.html"):
        self.output_path = output_path
        self.web_page_path = web_page_path
        
        # Public sources; none of these need a login
        self.tools_url = "https://packages-prod.broadcom.com/tools/releases/latest/windows/"
        self.tools_versions_url = "https://packages-prod.broadcom.com/tools/versions"
        self.esxi_url = "https://endoflife.date/api/v1/products/esxi/"
        self.vcenter_url = "https://endoflife.date/api/v1/products/vcenter/"
        self._next_techdocs_request = 0.0

    def get_timestamp(self) -> str:
        """Get current timestamp in ISO format."""
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    def _get(self, url: str) -> str:
        """Fetch a public page. Raises requests.RequestException on failure."""
        # Broadcom's robots.txt asks for 10 seconds between requests to techdocs.
        if urlparse(url).hostname == TECHDOCS_HOST:
            wait = self._next_techdocs_request - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_techdocs_request = time.monotonic() + TECHDOCS_DELAY
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        response.raise_for_status()
        response.encoding = "utf-8"
        return response.text

    @staticmethod
    def _page_text(page: str) -> str:
        """Reduce an HTML page to plain text with single spaces."""
        text = re.sub(r'<(script|style)\b.*?</\1>|<[^>]+>', ' ', page, flags=re.DOTALL | re.IGNORECASE)
        return re.sub(r'\s+', ' ', html_lib.unescape(text))

    @staticmethod
    def _warn(message: str) -> None:
        """Log a warning that also shows up as an annotation on the GitHub Actions run."""
        logger.warning(message)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning::{message}", flush=True)

    @staticmethod
    def _is_valid(info) -> bool:
        return (isinstance(info, dict)
                and bool(re.search(r'\d+\.\d+', info.get("Version", "")))
                and bool(re.fullmatch(r'\d{7,9}', info.get("BuildNumber", ""))))

    def _load_previous(self) -> Dict:
        try:
            with open(self.output_path, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _keep_previous(self, previous: Dict, name: str) -> Dict:
        """Fall back to the previous version of a product that could not be checked, marked as stale."""
        if self._is_valid(previous):
            self._warn(f"{name} could not be checked; keeping {previous['Version']}")
            return {**previous, "Stale": True}
        self._warn(f"{name} could not be checked and there is no previous version")
        return {}

    @staticmethod
    def _mark_stale(product: Dict) -> Dict:
        return {k: {**v, "Stale": True} if isinstance(v, dict) and v else v for k, v in product.items()}

    def scrape_tools_version_info(self) -> Optional[Dict]:
        """
        Read the latest VMware Tools version from Broadcom's public download server.

        The Windows download folder gives the version, build and date (when the
        file was uploaded). The version-mapping file gives the internal version.
        """
        try:
            logger.info("Checking VMware Tools")
            listing = self._page_text(self._get(self.tools_url))
            match = re.search(r'VMware-tools-windows-([\d.]+)-(\d+)\.iso (\d{4}-\d{2}-\d{2})', listing)
            if not match:
                logger.error("No VMware Tools ISO found in the download folder")
                return None
            version, build, date = match.groups()

            # Columns: internal version, ESX version, [ESX build], Tools version, Tools build
            mapping = self._get(self.tools_versions_url)
            internal = re.search(rf'^(\d+)\s+esx/.*\s{re.escape(version)}\s+{build}\s*$', mapping, re.MULTILINE)
            if not internal:
                logger.warning(f"No internal version listed for VMware Tools {version}")

            return {
                # Four parts, as Broadcom writes it in its build list
                "Version": version + ".0" * (3 - version.count(".")),
                "ReleaseDate": datetime.strptime(date, "%Y-%m-%d").strftime("%m/%d/%Y"),
                "BuildNumber": build,
                "ToolInternalVersion": internal.group(1) if internal else "",
                "LastUpdated": self.get_timestamp(),
                "SourceUrl": self.tools_url
            }
        except Exception as e:
            logger.error(f"Error checking VMware Tools: {e}")
            return None

    def _read_release_notes(self, product: str, line: str, latest: Dict) -> Dict:
        """
        Read one ESX or vCenter release from Broadcom's release notes.

        Args:
            product: "ESX" or "vCenter"
            line: release line, e.g. "8.0"
            latest: the "latest" object from endoflife.date (name and link)

        Raises ValueError if the page does not confirm the release.
        """
        # endoflife.date writes both "8.0 Update 3m" and "8.0 U3m"
        release = re.sub(r'\s+U(?:pdate\s*)?(?=\d)', ' Update ', latest.get("name") or "").strip()
        link = latest.get("link") or ""
        url = urlparse(link)
        if url.scheme != "https" or url.hostname != TECHDOCS_HOST:
            raise ValueError("no release notes link")

        text = self._page_text(self._get(link))
        product_pattern = r'ESXi?' if product == "ESX" else r'vCenter(?: Server)?'
        # e.g. "VMware vCenter 8.0 Update 3m | 19 NOV 2026 | ISO Build 25934264"
        match = re.search(rf'VMware {product_pattern} {re.escape(release)} \| '
                          r'(\d{1,2}) ([A-Za-z]{3})[A-Za-z]* (\d{4}) \| (?:ISO )?Build:? ?(\d{7,9})\b', text)
        if not match:
            raise ValueError(f"the release notes do not confirm {release}")
        day, month, year, build = match.groups()
        date = datetime.strptime(f"{day} {month.title()} {year}", "%d %b %Y")

        if product == "ESX":
            name = f"{'ESX' if int(line.split('.')[0]) >= 9 else 'ESXi'} {release}"
            return {
                "Version": name,
                "ReleaseName": name,
                "ReleaseDate": date.strftime("%Y/%m/%d"),
                "BuildNumber": build,
                "AvailableAs": "",  # not in the release notes; kept so the JSON layout is unchanged
                "SourceUrl": link
            }

        info = {"Version": release}
        if "Update" in release:
            # The full version is only in the file name: ...Appliance-8.0.3.01200-25934264-patch-FP.iso
            full = re.search(rf'VMware-vCenter-Server-Appliance-([\d.]+)[-.]{build}-', text)
            if full:
                info["Version"] = full.group(1)
            info["ReleaseName"] = f"vCenter Server {release}"
        info.update({"ReleaseDate": date.strftime("%Y-%m-%d"), "BuildNumber": build, "SourceUrl": link})
        return info

    def _scrape_product(self, product: str, api_url: str, keys: Dict[str, str], previous: Dict) -> Optional[Dict]:
        """
        Find the latest release of each line on endoflife.date and confirm it in
        Broadcom's release notes. Returns None if nothing could be checked.
        """
        try:
            logger.info(f"Checking {product}")
            releases = {r["name"]: r for r in json.loads(self._get(api_url))["result"]["releases"]}
        except Exception as e:
            logger.error(f"Error reading {api_url}: {e}")
            releases = {}

        newest = max(tuple(map(int, line.split("."))) for line in keys)
        for line in releases:
            if re.fullmatch(r'\d+\.\d+', line) and tuple(map(int, line.split("."))) > newest:
                self._warn(f"{product} {line} exists but is not on the dashboard yet")

        result, checked = {}, 0
        for line, key in keys.items():
            old = previous.get(key) or {}
            try:
                latest = (releases.get(line) or {}).get("latest") or {}
                if latest.get("link") and old.get("SourceUrl") == latest["link"] and self._is_valid(old):
                    # Same release as last time, so the release notes need not be read again
                    info = {k: v for k, v in old.items() if k != "Stale"}
                else:
                    info = self._read_release_notes(product, line, latest)
                checked += 1
                logger.info(f"{key}: {info['Version']}, build {info['BuildNumber']}, {info['ReleaseDate']}")
            except Exception as e:
                logger.error(f"{key}: {e}")
                info = self._keep_previous(old, f"{product} {line}")
            result[key] = info

        if not checked:
            return None
        result["LastUpdated"] = self.get_timestamp()
        result["SourceUrl"] = api_url
        return result

    def scrape_esxi_version_info(self, previous: Dict) -> Optional[Dict]:
        """Get the latest release of each ESX line."""
        return self._scrape_product("ESX", self.esxi_url, {
            "9.1": "ESX_9_1", "9.0": "ESX_9_0", "8.0": "ESXi_8_0", "7.0": "ESXi_7_0"}, previous)

    def scrape_vcenter_version_info(self, previous: Dict) -> Optional[Dict]:
        """Get the latest release of each vCenter line."""
        return self._scrape_product("vCenter", self.vcenter_url, {
            "9.1": "vCenter_9_1", "9.0": "vCenter_9_0", "8.0": "vCenter_8_0", "7.0": "vCenter_7_0"}, previous)

    def update_json_file(self, tools_info: Dict, esxi_info: Dict, vcenter_info: Dict) -> bool:
        """
        Update the JSON file with new version information.
        
        Args:
            tools_info: Dictionary containing VMware Tools version information
            esxi_info: Dictionary containing ESXi version information
            vcenter_info: Dictionary containing vCenter version information
            
        Returns:
            True if successful, False otherwise
        """
        try:
            # Create the new entry
            new_entry = {
                "LastUpdated": self.get_timestamp(),
                "VMwareTools": tools_info,
                "ESXi": esxi_info,
                "vCenter": vcenter_info
            }
            
            # Write new data to file (overwriting existing content)
            with open(self.output_path, 'w', encoding='utf-8') as f:
                json.dump(new_entry, f, indent=2, ensure_ascii=False)
            
            logger.info(f"Overwrote JSON file: {self.output_path}")
            return True
            
        except Exception as e:
            logger.error(f"Error updating JSON file: {e}")
            return False
    
    @staticmethod
    def _iso_date(value: str) -> str:
        """Normalise the KB date formats (YYYY/MM/DD, YYYY-MM-DD, MM/DD/YYYY) to YYYY-MM-DD."""
        if not value:
            return ""
        for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(value.strip(), fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return ""

    @staticmethod
    def _pretty_date(iso: str, fallback: str) -> str:
        """Format an ISO date as '12 Oct 2026', or return the raw value if it could not be parsed."""
        if not iso:
            return fallback or "Date not found"
        d = datetime.strptime(iso, "%Y-%m-%d")
        return f"{d.day} {d.strftime('%b %Y')}"

    def _release_cell(self, info: Dict, product_label: str, prefixes: List[str]) -> str:
        """Render one ESX or vCenter cell of the release matrix."""
        esc = html_lib.escape
        if not info or not info.get('Version'):
            return (f'<div class="cell" role="cell"><span class="cell-product">{esc(product_label)}</span>'
                    '<p class="missing">No version information available yet.</p></div>')

        def strip(text: str) -> str:
            for p in prefixes:
                if text.startswith(p):
                    return text[len(p):]
            return text

        version = strip(info.get('Version', ''))
        release = strip(info.get('ReleaseName', '') or '')
        title, subtitle = (release, version) if release and release != version else (version, '')
        build = info.get('BuildNumber', '')
        iso = self._iso_date(info.get('ReleaseDate', ''))
        available = info.get('AvailableAs', '')

        parts = [f'<div class="cell" role="cell" data-date="{iso}">',
                 f'<span class="cell-product">{esc(product_label)}</span>',
                 '<div class="cell-head">',
                 f'<h3 class="release">{esc(title)}</h3>']
        if available:
            parts.append(f'<span class="kind" title="Available as">{esc(available)}</span>')
        parts.append('</div>')
        if subtitle:
            parts.append(f'<p class="version">{esc(subtitle)}</p>')
        parts.append('<div class="build-row">'
                     f'<span class="build" title="Build number">{esc(build)}</span>'
                     f'<button type="button" class="copy" data-copy="{esc(build)}" '
                     f'aria-label="Copy build {esc(build)}">Copy</button></div>')
        parts.append(f'<p class="date"><time datetime="{iso}">'
                     f'{esc(self._pretty_date(iso, info.get("ReleaseDate", "")))}</time>'
                     '<span class="age"></span></p>')
        if info.get('Stale'):
            parts.append('<p class="stale">May be outdated: the last check failed.</p>')
        parts.append('</div>')
        return "".join(parts)

    def create_html_display(self, tools_info: Dict, esxi_info: Dict, vcenter_info: Dict) -> bool:
        """
        Create an HTML display page with the version information.

        Args:
            tools_info: Dictionary containing VMware Tools version information
            esxi_info: Dictionary containing ESXi version information
            vcenter_info: Dictionary containing vCenter version information

        Returns:
            True if successful, False otherwise
        """
        try:
            esc = html_lib.escape
            last_updated = self.get_timestamp()
            tools = tools_info or {}
            esxi_info = esxi_info or {}
            vcenter_info = vcenter_info or {}

            # Release lines, newest first: (line, ESX key, vCenter key, note)
            lines = [
                ("9.1", "ESX_9_1", "vCenter_9_1", ""),
                ("9.0", "ESX_9_0", "vCenter_9_0", ""),
                ("8.0", "ESXi_8_0", "vCenter_8_0", ""),
                ("7.0", "ESXi_7_0", "vCenter_7_0", "General support ended October 2025"),
            ]

            rows = []
            for line, esx_key, vc_key, note in lines:
                note_html = f'<span class="line-note">{esc(note)}</span>' if note else ''
                rows.append(
                    '<div class="line" role="row">'
                    f'<div class="spine" role="rowheader"><span class="line-no">{line}</span>{note_html}</div>'
                    + self._release_cell(esxi_info.get(esx_key, {}), "ESX / ESXi", ["ESXi ", "ESX "])
                    + self._release_cell(vcenter_info.get(vc_key, {}), "vCenter Server", ["vCenter Server "])
                    + '</div>')

            tools_iso = self._iso_date(tools.get('ReleaseDate', ''))
            tools_build = esc(tools.get('BuildNumber', ''))
            if tools.get('Version'):
                tools_html = f"""
    <div class="tools-body" data-date="{tools_iso}">
      <dl class="tools-facts">
        <div><dt>Version</dt><dd><span class="big">{esc(tools.get('Version', ''))}</span></dd></div>
        <div><dt>Build</dt><dd><span class="big">{tools_build}</span>
          <button type="button" class="copy" data-copy="{tools_build}" aria-label="Copy build {tools_build}">Copy</button></dd></div>
        <div><dt>Internal version</dt><dd>{esc(tools.get('ToolInternalVersion', ''))}</dd></div>
        <div><dt>Released</dt><dd><span><time datetime="{tools_iso}">{esc(self._pretty_date(tools_iso, tools.get('ReleaseDate', '')))}</time><span class="age"></span></span></dd></div>
      </dl>
      {'<p class="stale">May be outdated: the last check failed.</p>' if tools.get('Stale') else ''}
      <a class="download" href="https://packages-prod.broadcom.com/tools/releases/latest/windows/" target="_blank" rel="noopener">Download for Windows</a>
    </div>"""
            else:
                tools_html = '<div class="tools-body"><p class="missing">No version information available yet.</p></div>'

            year = datetime.now().year
            html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>VMware Versions</title>
<meta name="description" content="Latest ESX, vCenter Server and VMware Tools builds, read from Broadcom's public release notes.">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700&family=Barlow:wght@400;500;600&display=swap" rel="stylesheet">
<style>{self._DASHBOARD_CSS}</style>
</head>
<body>
<main class="page">
  <header class="masthead">
    <div>
      <h1>VMware versions</h1>
      <p class="lede">The latest ESX, vCenter Server and VMware Tools builds for each release line, read from Broadcom&rsquo;s public release notes.</p>
    </div>
    <p class="checked">Last checked<br><time datetime="{esc(last_updated.replace(' ', 'T'))}">{esc(last_updated)}</time></p>
  </header>

  <section class="matrix" role="table" aria-label="Latest builds per release line">
    <div class="matrix-head" role="row">
      <span role="columnheader"><span class="sr-only">Release line</span></span>
      <span role="columnheader">ESX / ESXi</span>
      <span role="columnheader">vCenter Server</span>
    </div>
    {''.join(rows)}
  </section>

  <section class="tools" aria-labelledby="tools-title">
    <h2 id="tools-title">VMware Tools</h2>
    {tools_html}
  </section>

  <p class="legend"><span class="dot" aria-hidden="true"></span>Released in the last 30 days</p>

  <footer class="footer">
    <p>Sources: Broadcom&rsquo;s <a href="https://techdocs.broadcom.com/" target="_blank" rel="noopener">release notes</a> and
      <a href="{esc(self.tools_url)}" target="_blank" rel="noopener">VMware Tools downloads</a>. Latest
      <a href="https://endoflife.date/esxi" target="_blank" rel="noopener">ESX</a> and
      <a href="https://endoflife.date/vcenter" target="_blank" rel="noopener">vCenter Server</a> releases from endoflife.date.</p>
    <p>&copy; {year} <a href="https://www.ivobeerens.nl" target="_blank" rel="noopener">www.ivobeerens.nl</a></p>
  </footer>
</main>
<div class="toast" role="status" aria-live="polite"></div>
<script>{self._DASHBOARD_JS}</script>
</body>
</html>
"""
            with open(self.web_page_path, 'w', encoding='utf-8') as f:
                f.write(html_content)

            logger.info(f"Created HTML display page: {self.web_page_path}")
            return True

        except Exception as e:
            logger.error(f"Error creating HTML display: {e}")
            return False

    _DASHBOARD_CSS = """
:root {
  --bg: #E9EEF2; --panel: #FFFFFF; --ink: #14243A; --muted: #56677A;
  --rule: #CFD8E0; --spine: #1D3A5F; --spine-ink: #E4ECF4; --spine-muted: #A9BCCF;
  --new: #C77700; --link: #1F5FA8; --on-link: #FFFFFF; --kind-bg: #E2E9F0;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0E1A29; --panel: #15243A; --ink: #E3EAF1; --muted: #9AABBD;
    --rule: #263A52; --spine: #0A1320; --spine-ink: #E3EAF1; --spine-muted: #8296AB;
    --new: #F2A900; --link: #84B6EE; --on-link: #0A1320; --kind-bg: #1F3350;
    color-scheme: dark;
  }
}
:root[data-theme="dark"] {
  --bg: #0E1A29; --panel: #15243A; --ink: #E3EAF1; --muted: #9AABBD;
  --rule: #263A52; --spine: #0A1320; --spine-ink: #E3EAF1; --spine-muted: #8296AB;
  --new: #F2A900; --link: #84B6EE; --on-link: #0A1320; --kind-bg: #1F3350;
  color-scheme: dark;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg); color: var(--ink);
  font-family: "Barlow", system-ui, sans-serif; font-size: 1rem; line-height: 1.5;
  font-variant-numeric: tabular-nums; -webkit-font-smoothing: antialiased;
}
a { color: var(--link); text-underline-offset: 0.18em; }
a:focus-visible, button:focus-visible { outline: 2px solid var(--link); outline-offset: 2px; border-radius: 2px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }

.page { max-width: 1080px; margin: 0 auto; padding: 56px 24px 40px; }

.masthead { display: flex; justify-content: space-between; align-items: flex-end; gap: 24px; margin-bottom: 36px; }
.masthead h1 {
  font-family: "Barlow Condensed", sans-serif; font-weight: 700;
  font-size: clamp(2.6rem, 6vw, 4rem); line-height: 0.95; letter-spacing: -0.01em;
}
.lede { margin-top: 12px; max-width: 52ch; color: var(--muted); font-size: 1.0625rem; }
.checked { text-align: right; color: var(--muted); font-size: 0.875rem; line-height: 1.35; white-space: nowrap; }
.checked time { color: var(--ink); font-weight: 600; font-size: 1rem; }

/* Release matrix: one row per release line, ESX and vCenter side by side */
.matrix { background: var(--panel); border: 1px solid var(--rule); border-radius: 6px; overflow: hidden; }
.matrix-head, .line { display: grid; grid-template-columns: 148px 1fr 1fr; }
.matrix-head { background: var(--spine); color: var(--spine-muted); font-weight: 500; font-size: 0.9375rem; }
.matrix-head > span { padding: 12px 28px; }
.line + .line { border-top: 1px solid var(--rule); }
.line + .line .spine { box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08); }

.spine { background: var(--spine); color: var(--spine-ink); padding: 18px 20px 20px 24px; display: flex; flex-direction: column; gap: 6px; }
.line-no {
  font-family: "Barlow Condensed", sans-serif; font-weight: 600;
  font-size: 4.25rem; line-height: 0.9; letter-spacing: -0.02em;
}
.line-note { font-size: 0.8125rem; line-height: 1.3; color: var(--spine-muted); max-width: 13ch; }

.cell { position: relative; padding: 22px 28px; min-width: 0; }
.cell + .cell { border-left: 1px solid var(--rule); }
.cell-product { display: none; color: var(--muted); font-size: 0.875rem; font-weight: 500; margin-bottom: 4px; }
.cell-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.release { font-size: 1.1875rem; font-weight: 600; line-height: 1.25; }
.kind { flex: none; font-size: 0.8125rem; font-weight: 500; color: var(--muted); background: var(--kind-bg); padding: 1px 8px; border-radius: 3px; }
.version { color: var(--muted); font-size: 0.9375rem; margin-top: 2px; }
.build-row { display: flex; align-items: baseline; gap: 12px; margin-top: 10px; }
.build, .big {
  font-family: "Barlow Condensed", sans-serif; font-weight: 600;
  font-size: 1.875rem; line-height: 1.05; letter-spacing: 0.01em;
}
.copy {
  font: inherit; font-size: 0.875rem; font-weight: 500; color: var(--link);
  background: none; border: 0; padding: 2px 0; cursor: pointer;
  text-decoration: underline; text-decoration-color: transparent; text-underline-offset: 0.18em;
}
.copy:hover { text-decoration-color: currentColor; }
.date { margin-top: 8px; color: var(--muted); font-size: 0.9375rem; }
.age:not(:empty)::before { content: ", "; }
.is-new::before {
  content: ""; position: absolute; left: 0; top: 24px; width: 4px; height: 28px;
  background: var(--new); border-radius: 0 2px 2px 0;
}
.is-new .age { color: var(--ink); font-weight: 600; }
.stale { margin-top: 8px; font-size: 0.9375rem; font-weight: 600; }
.missing { color: var(--muted); font-style: italic; }

/* VMware Tools strip */
.tools {
  margin-top: 24px; background: var(--panel); border: 1px solid var(--rule); border-radius: 6px;
  display: grid; grid-template-columns: 148px 1fr; overflow: hidden;
}
.tools h2 {
  background: var(--spine); color: var(--spine-ink); padding: 20px 20px 20px 24px;
  font-family: "Barlow Condensed", sans-serif; font-weight: 600; font-size: 1.625rem; line-height: 1.05;
}
.tools-body { position: relative; padding: 20px 28px; display: flex; align-items: center; justify-content: space-between; gap: 20px 32px; flex-wrap: wrap; }
.tools-facts { display: flex; flex-wrap: wrap; gap: 8px 40px; }
.tools-facts dt { color: var(--muted); font-size: 0.875rem; }
.tools-facts dd { font-weight: 500; font-size: 1.0625rem; display: flex; align-items: baseline; gap: 10px; min-height: 2rem; align-items: flex-end; }
.download {
  flex: none; font-weight: 600; text-decoration: none; color: var(--on-link); background: var(--link);
  padding: 10px 18px; border-radius: 4px;
}
.download:hover { text-decoration: underline; }

.legend { margin-top: 16px; color: var(--muted); font-size: 0.875rem; display: flex; align-items: center; gap: 8px; }
.legend .dot { width: 4px; height: 16px; background: var(--new); border-radius: 1px; }

.footer { margin-top: 40px; padding-top: 18px; border-top: 1px solid var(--rule); color: var(--muted); font-size: 0.875rem; }
.footer p { max-width: 75ch; }
.footer p + p { margin-top: 4px; }

.toast {
  position: fixed; left: 50%; bottom: 24px; transform: translate(-50%, 12px); opacity: 0;
  background: var(--spine); color: var(--spine-ink); padding: 8px 16px; border-radius: 4px; font-weight: 500;
  transition: opacity .18s ease, transform .18s ease; pointer-events: none;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); }

@media (max-width: 760px) {
  .page { padding: 32px 16px; }
  .masthead { flex-direction: column; align-items: flex-start; margin-bottom: 24px; }
  .checked { text-align: left; }
  .matrix-head { display: none; }
  .line { grid-template-columns: 1fr; }
  .spine { flex-direction: row; align-items: baseline; gap: 14px; padding: 10px 16px; }
  .line-no { font-size: 2.75rem; }
  .line-note { max-width: none; }
  .cell { padding: 18px 16px; }
  .cell + .cell { border-left: 0; border-top: 1px solid var(--rule); }
  .cell-product { display: block; }
  .tools { grid-template-columns: 1fr; }
  .tools h2 { padding: 12px 16px; }
  .tools-body { padding: 18px 16px; }
  .tools-facts { gap: 12px 28px; }
}
@media (prefers-reduced-motion: reduce) { .toast { transition: none; } }
"""

    _DASHBOARD_JS = """
(function () {
  var DAY = 86400000, today = new Date(); today.setHours(0, 0, 0, 0);
  document.querySelectorAll('[data-date]').forEach(function (el) {
    var iso = el.getAttribute('data-date'); if (!iso) return;
    var p = iso.split('-'), d = new Date(+p[0], +p[1] - 1, +p[2]);
    var days = Math.round((today - d) / DAY), text;
    if (days < 0) return;
    if (days === 0) text = 'today';
    else if (days === 1) text = 'yesterday';
    else if (days < 60) text = days + ' days ago';
    else if (days < 730) text = Math.round(days / 30.44) + ' months ago';
    else text = Math.floor(days / 365.25) + ' years ago';
    var age = el.querySelector('.age'); if (age) age.textContent = text;
    if (days <= 30) el.classList.add('is-new');
  });
  var toast = document.querySelector('.toast'), timer;
  function show(msg) {
    toast.textContent = msg; toast.classList.add('show');
    clearTimeout(timer); timer = setTimeout(function () { toast.classList.remove('show'); }, 1800);
  }
  var FAIL = 'Copy failed. Select the build number and copy it manually.';
  document.querySelectorAll('.copy').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var value = btn.getAttribute('data-copy');
      var done = function () {
        btn.textContent = 'Copied'; show('Copied build ' + value);
        setTimeout(function () { btn.textContent = 'Copy'; }, 1800);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(value).then(done, function () { show(FAIL); });
      } else {
        var ta = document.createElement('textarea'); ta.value = value; document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy') ? done() : show(FAIL); } catch (e) { show(FAIL); }
        ta.remove();
      }
    });
  });
})();
"""
    
    def run(self) -> bool:
        """
        Main execution method.
        
        Returns:
            True if successful, False otherwise
        """
        logger.info("=== VMware Versions Scraper ===")
        logger.info(f"Starting version check at {self.get_timestamp()}")
        
        previous = self._load_previous()
        tools_info = self.scrape_tools_version_info()
        esxi_info = self.scrape_esxi_version_info(previous.get("ESXi") or {})
        vcenter_info = self.scrape_vcenter_version_info(previous.get("vCenter") or {})

        if tools_info or esxi_info or vcenter_info:
            # A product that failed completely keeps its previous versions
            if not tools_info:
                tools_info = self._keep_previous(previous.get("VMwareTools") or {}, "VMware Tools")
            if not esxi_info:
                esxi_info = self._mark_stale(previous.get("ESXi") or {})
            if not vcenter_info:
                vcenter_info = self._mark_stale(previous.get("vCenter") or {})

            # Update JSON file
            if self.update_json_file(tools_info or {}, esxi_info or {}, vcenter_info or {}):
                logger.info("✓ JSON file updated successfully")
            else:
                logger.error("✗ Failed to update JSON file")
                return False
            
            # Create HTML display
            if self.create_html_display(tools_info or {}, esxi_info or {}, vcenter_info or {}):
                logger.info("✓ HTML display page created successfully")
                logger.info("You can open the HTML file in your browser to view the results")
            else:
                logger.error("✗ Failed to create HTML display")
                return False
            
            return True
        else:
            logger.error("✗ Failed to retrieve any version information")
            return False


def main():
    """Main function to run the scraper."""
    import argparse
    
    parser = argparse.ArgumentParser(description='VMware Versions Scraper')
    parser.add_argument('--output', '-o', default='vmware-versions.json',
                       help='Path for the JSON file (default: vmware-versions.json)')
    parser.add_argument('--webpage', '-w', default='vmware-versions.html',
                       help='Path for the HTML display page (default: vmware-versions.html)')
    
    args = parser.parse_args()
    
    scraper = VMwareVersionScraper(output_path=args.output, web_page_path=args.webpage)
    
    success = scraper.run()
    
    if success:
        logger.info(f"Script completed at {scraper.get_timestamp()}")
        sys.exit(0)
    else:
        logger.error("Script failed")
        sys.exit(1)


if __name__ == "__main__":
    main() 