"""NNMi collector using the SOAP web services.

Nodes come from the NodeBean service, open incidents from the IncidentBean
service. We use raw SOAP envelopes over httpx + lxml rather than zeep: NNMi's
WSDLs are large and often fight zeep's schema parsing, and hand-built envelopes
keep the dependency surface small and predictable.

The envelope shape (a ``filt:expression`` ``arg0`` carrying ``offset`` /
``maxObjects`` / a condition) and the ``*.sdk.nms.ov.hp.com`` namespaces match
the NNMi SDK web-service contract; the services live at the server root (not the
``/nnm`` console path), with an empty ``SOAPAction`` header.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from lxml import etree

from app.collectors import mock_data
from app.collectors.base import BaseCollector, CollectorError
from app.config import Settings
from app.models import HostStatus, SourcePlatform
from app.normalizer import nnmi_severity_label, normalize_nnmi_severity
from app.servers import ServerConfig

# NNMi status string -> normalized host status.
_NNMI_STATUS = {
    "NORMAL": HostStatus.up,
    "WARNING": HostStatus.up,
    "MINOR": HostStatus.up,
    "MAJOR": HostStatus.down,
    "CRITICAL": HostStatus.down,
    "DISABLED": HostStatus.unknown,
    "UNKNOWN": HostStatus.unknown,
    "NO_STATUS": HostStatus.unknown,
}

_NODE_NS = "http://node.sdk.nms.ov.hp.com/"
_INCIDENT_NS = "http://incident.sdk.nms.ov.hp.com/"
_IPADDR_NS = "http://ipaddress.sdk.nms.ov.hp.com/"

_PAGE_SIZE = 500
_MAX_PAGES = 40  # safety cap (up to 20k objects/entity)
# IPAddressBean can be much larger than the node table (many IPs per node), so
# allow deeper paging when filling in missing node IPs — bounded, and we
# early-exit as soon as every wanted node has an address.
_IP_MAX_PAGES = 400
_TIMEOUT = 120.0

# SOAP request envelope: an AND expression carrying paging constraints and one
# condition (NNMi SDK filter grammar).
_SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
_FILTER_NS = "http://filter.sdk.nms.ov.hp.com/"
_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
_LIFECYCLE_CLOSED = "com.hp.nms.incident.lifecycle.Closed"

# Generic template for node / IP-address queries (single condition).
_SOAP_TEMPLATE = (
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:svc="{ns}">'
    "<soapenv:Header/>"
    "<soapenv:Body>"
    "<svc:{operation}>"
    '<arg0 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
    ' xmlns:filt="http://filter.sdk.nms.ov.hp.com/" xsi:type="filt:expression">'
    "<operator>AND</operator>"
    '<subFilters xsi:type="filt:constraint">'
    "<name>offset</name><value>{offset}</value></subFilters>"
    '<subFilters xsi:type="filt:constraint">'
    "<name>maxObjects</name><value>{max_objects}</value></subFilters>"
    '<subFilters xsi:type="filt:condition">'
    "<name>{cond_field}</name><operator>{cond_op}</operator>"
    "<value>{cond_value}</value></subFilters>"
    "</arg0>"
    "</svc:{operation}>"
    "</soapenv:Body>"
    "</soapenv:Envelope>"
)


def _build_incident_envelope(offset: int, page_size: int) -> str:
    """Build a getIncidents SOAP envelope matching the NNMi SDK convention.

    Exactly replicates the envelope shape used by the proven standalone
    NNMi incident export script: XML declaration present, all namespace
    prefixes on the Envelope, lifecycle filter using the full enum value.
    """
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{_SOAP_NS}"'
        f' xmlns:inc="{_INCIDENT_NS}"'
        f' xmlns:flt="{_FILTER_NS}"'
        f' xmlns:xsi="{_XSI_NS}">'
        "<soapenv:Header/>"
        "<soapenv:Body>"
        "<inc:getIncidents>"
        '<arg0 xsi:type="flt:expression">'
        "<operator>AND</operator>"
        '<subFilters xsi:type="flt:condition">'
        "<name>lifecycleState</name>"
        "<operator>NE</operator>"
        f"<value>{_LIFECYCLE_CLOSED}</value>"
        "</subFilters>"
        '<subFilters xsi:type="flt:constraint">'
        f"<name>offset</name><value>{offset}</value>"
        "</subFilters>"
        '<subFilters xsi:type="flt:constraint">'
        f"<name>maxObjects</name><value>{page_size}</value>"
        "</subFilters>"
        "</arg0>"
        "</inc:getIncidents>"
        "</soapenv:Body>"
        "</soapenv:Envelope>"
    )


class NnmiCollector(BaseCollector):
    """Collects nodes and open incidents from one NNMi instance via SOAP."""

    name = "nnmi"
    platform = SourcePlatform.nnmi

    def __init__(self, config: ServerConfig, settings: Settings) -> None:
        super().__init__(config, settings)
        base = config.url.rstrip("/")
        # SOAP web services live at the server root, NOT under the "/nnm"
        # console webapp path; strip it so we don't get a 403.
        for suffix in ("/nnm", "/nnmi"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)]
                break
        self._base = base

    # --- SOAP plumbing ------------------------------------------------------

    def _soap_post(self, path: str, envelope: str) -> bytes:
        """POST a SOAP envelope to ``base+path`` and return the raw response."""
        url = self._base + path
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": '""',
        }
        auth = (self.config.user, self.config.password)
        with self._client(timeout=_TIMEOUT, headers=headers, auth=auth) as client:
            resp = self._request_with_retries(
                client, "POST", url, content=envelope.encode("utf-8")
            )
        if resp.status_code == 403:
            raise CollectorError(
                f"403 Forbidden from {url}. Ensure the NNMi account "
                f"'{self.config.user}' has the 'Web Service Clients' role."
            )
        if resp.status_code == 401:
            raise CollectorError(f"401 Unauthorized from {url} — check credentials.")
        resp.raise_for_status()
        return resp.content

    @staticmethod
    def _parse_items(xml_bytes: bytes) -> list[dict]:
        """Parse SOAP response records into dicts of their simple children.

        Handles two NNMi response layouts:
        1. Array format: ``<return><item>…</item><item>…</item></return>``
        2. Per-record format: ``<return>…fields…</return>`` (one per record)

        Nested structures (children that themselves have element children, e.g.
        capabilities or custom attributes) are flattened into ``name=value``
        strings rather than dropped, matching the NNMi SDK export convention.
        """
        try:
            root = etree.fromstring(xml_bytes)
        except etree.XMLSyntaxError as exc:  # pragma: no cover - defensive
            raise CollectorError(f"invalid SOAP response: {exc}") from exc

        # Surface SOAP faults as clear errors instead of silent empties.
        faults = root.xpath("//*[local-name()='Fault']")
        if faults:
            strings = faults[0].xpath(".//*[local-name()='faultstring']/text()")
            msg = strings[0] if strings else "SOAP fault"
            raise CollectorError(f"NNMi SOAP fault: {msg}")

        items: list[dict] = []

        # --- Format 1: array of <item> elements ---
        for el in root.iter():
            if etree.QName(el).localname != "item":
                continue
            ancestor = el.getparent()
            nested = False
            while ancestor is not None:
                if etree.QName(ancestor).localname == "item":
                    nested = True
                    break
                ancestor = ancestor.getparent()
            if nested:
                continue
            items.append(NnmiCollector._flatten_record(el))

        if items:
            return [r for r in items if r]

        # --- Format 2: one <return> per record (no <item> wrappers) ---
        for el in root.iter():
            if etree.QName(el).localname != "return":
                continue
            has_items = any(
                etree.QName(c).localname == "item" for c in el
            )
            if has_items:
                continue
            if len(el):
                items.append(NnmiCollector._flatten_record(el))

        return [r for r in items if r]

    @staticmethod
    def _flatten_record(el) -> dict[str, str]:
        """Flatten one record element into a dict of simple fields.

        Nested children (e.g. custom attributes with name/value pairs) are
        joined as ``name=value`` strings so nothing is silently dropped.
        """
        record: dict[str, str] = {}
        for child in el:
            key = etree.QName(child).localname
            if len(child):
                kids = {
                    etree.QName(k).localname: (k.text or "").strip()
                    for k in child
                }
                if "name" in kids and "value" in kids:
                    val = f"{kids['name']}={kids['value']}"
                else:
                    val = ", ".join(
                        f"{k}={v}" for k, v in kids.items() if v
                    )
            else:
                val = (child.text or "").strip()
            if record.get(key):
                record[key] = f"{record[key]}; {val}"
            else:
                record[key] = val
        return record

    def _iter_pages(
        self,
        path: str,
        ns: str,
        operation: str,
        cond: tuple[str, str, str],
        max_pages: int = _MAX_PAGES,
    ):
        """Yield successive pages (lists of item dicts) for one entity/condition."""
        offset = 0
        for _ in range(max_pages):
            envelope = _SOAP_TEMPLATE.format(
                ns=ns,
                operation=operation,
                offset=offset,
                max_objects=_PAGE_SIZE,
                cond_field=cond[0],
                cond_op=cond[1],
                cond_value=cond[2],
            )
            page = self._parse_items(self._soap_post(path, envelope))
            yield page
            if len(page) < _PAGE_SIZE:
                return
            offset += _PAGE_SIZE

    def _fetch(
        self,
        path: str,
        ns: str,
        operation: str,
        cond: tuple[str, str, str],
    ) -> list[dict]:
        """Fetch all pages for one entity/condition."""
        rows: list[dict] = []
        for page in self._iter_pages(path, ns, operation, cond):
            rows.extend(page)
        return rows

    def _fetch_with_fallback(
        self, path: str, ns: str, operation: str
    ) -> list[dict]:
        """Fetch with the usual name-LIKE-% filter, falling back to id GE 0."""
        for cond in (("name", "LIKE", "%"), ("id", "GE", "0")):
            rows = self._fetch(path, ns, operation, cond)
            if rows:
                return rows
        return []

    @staticmethod
    def _first(record: dict, keys: tuple[str, ...]) -> str | None:
        """Return the first non-empty value among ``keys`` (case-insensitive)."""
        lowered = {k.lower(): v for k, v in record.items()}
        for k in keys:
            v = (record.get(k) or lowered.get(k.lower()) or "").strip()
            if v:
                return v
        return None

    #: Node fields that may carry the management IP, across NNMi versions.
    #: ``activeAddr`` is the node's active management address in current NNMi;
    #: the rest are older/alternate names kept as fallbacks.
    _IP_FIELDS = (
        "activeAddr",
        "managementAddress",
        "snmpAddress",
        "managementIpAddress",
        "primaryIpAddress",
        "ipAddress",
        "address",
    )

    _IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")

    #: IPAddressBean fields: the address value, and the node it's hosted on.
    _IPADDR_VALUE_FIELDS = ("ipValue", "ipAddress", "address", "value")
    _IPADDR_NODE_FIELDS = ("hostedOnId", "hostedOnNodeId", "nodeId", "hostedOn")

    def _node_ip(self, record: dict) -> str | None:
        """Resolve a node's IP: a dedicated address field, else an IP-only name."""
        ip = self._first(record, self._IP_FIELDS)
        if ip:
            return ip
        # Some nodes are identified only by their address (no DNS name), so the
        # name/longName is itself the IP.
        for key in ("longName", "name"):
            val = (record.get(key) or "").strip()
            if self._IPV4_RE.match(val):
                return val
        return None

    def _fetch_ip_by_node(self, wanted: set[str]) -> dict[str, str]:
        """Map ``node id -> a management IP`` from IPAddressBean (best-effort).

        Fills in nodes that carry no address on the node record itself (e.g.
        instances that only return a DNS name). Only addresses for the ``wanted``
        node ids are kept, and paging stops as soon as every wanted node has one
        — so a huge IP table isn't read in full. One non-loopback IPv4 per node.
        Any failure returns whatever was found so far and never breaks host
        collection.
        """
        by_node: dict[str, str] = {}
        if not wanted:
            return by_node
        try:
            # IPAddress has no "name" attribute, so the usual name-LIKE-% filter
            # 500s; query by id instead. Catch EVERYTHING — optional enrichment.
            pages = self._iter_pages(
                "/IPAddressBeanService/IPAddressBean",
                _IPADDR_NS,
                "getIPAddresses",
                ("id", "GE", "0"),
                max_pages=_IP_MAX_PAGES,
            )
            for page in pages:
                for r in page:
                    node_id = self._first(r, self._IPADDR_NODE_FIELDS)
                    if not node_id or node_id not in wanted or node_id in by_node:
                        continue
                    ip = self._first(r, self._IPADDR_VALUE_FIELDS)
                    if not ip or ip.startswith("127.") or ip == "0.0.0.0" \
                            or not self._IPV4_RE.match(ip):
                        continue
                    by_node[node_id] = ip
                if wanted <= by_node.keys():  # every wanted node found -> stop
                    break
        except Exception as exc:  # noqa: BLE001 — best-effort enrichment
            self.logger.warning("IPAddress fetch failed (partial, skipped): %s", exc)
        return by_node

    def _fetch_all_node_ips(self) -> dict[str, list[str]]:
        """Map ``node id -> [all IPs]`` from IPAddressBean (best-effort).

        Collects every non-loopback IPv4 for every node so that secondary
        interface IPs (not just the management address) are searchable via
        the ``ip_all`` column.
        """
        by_node: dict[str, list[str]] = {}
        try:
            pages = self._iter_pages(
                "/IPAddressBeanService/IPAddressBean",
                _IPADDR_NS,
                "getIPAddresses",
                ("id", "GE", "0"),
                max_pages=_IP_MAX_PAGES,
            )
            for page in pages:
                for r in page:
                    node_id = self._first(r, self._IPADDR_NODE_FIELDS)
                    if not node_id:
                        continue
                    ip = self._first(r, self._IPADDR_VALUE_FIELDS)
                    if not ip or ip.startswith("127.") or ip == "0.0.0.0" \
                            or not self._IPV4_RE.match(ip):
                        continue
                    by_node.setdefault(node_id, [])
                    if ip not in by_node[node_id]:
                        by_node[node_id].append(ip)
        except Exception as exc:  # noqa: BLE001 — best-effort enrichment
            self.logger.warning("IPAddress fetch (all) failed: %s", exc)
        return by_node

    # --- Read-only escape hatch (Runbook) -----------------------------------

    def get_nodes(self) -> list[dict]:
        """Every NNMi node, each carrying its best-resolved IP under ``"_ip"``.

        The same shape :meth:`ZabbixCollector.read_rpc` and Dynatrace's
        ``read_api``/``read_paginated`` give their scripts: reuses this
        collector's already-authenticated SOAP session rather than opening a
        second one, and only ever reads (``getNodes`` + the IPAddressBean
        fallback below — nothing here can change NNMi's configuration).
        :meth:`collect_hosts` is built on top of this same call.
        """
        records = self._fetch_with_fallback(
            "/NodeBeanService/NodeBean", _NODE_NS, "getNodes"
        )
        for r in records:
            r["_ip"] = self._node_ip(r)

        # Fetch ALL IPs from IPAddressBean — fills missing management IPs AND
        # populates _all_ips so secondary interface addresses are searchable.
        all_ips = self._fetch_all_node_ips()
        for r in records:
            node_id = str(r.get("id") or "")
            ips = all_ips.get(node_id, [])
            # Fill missing management IP from the first address found.
            if not r["_ip"] and ips:
                r["_ip"] = ips[0]
            # Always store every known IP for search.
            r["_all_ips"] = ips
        return records

    # --- Contract -----------------------------------------------------------

    def collect_hosts(self) -> list[dict]:
        if self.settings.mock_mode:
            return mock_data.mock_nnmi_hosts(self.instance)

        hosts: list[dict] = []
        for r in self.get_nodes():
            status_str = (r.get("status") or "UNKNOWN").upper()
            mgmt = (r.get("managementMode") or "").upper()
            if mgmt in ("NOTMANAGED", "OUTOFSERVICE", "UNMANAGED"):
                status = HostStatus.disabled
            else:
                status = _NNMI_STATUS.get(status_str, HostStatus.unknown)
            all_ips = r.get("_all_ips") or []
            primary_ip = r.get("_ip")
            # Ensure the management IP is first in the list.
            if primary_ip and primary_ip not in all_ips:
                all_ips = [primary_ip] + all_ips
            hosts.append({
                "external_id": r.get("id") or r.get("uuid") or r.get("name"),
                "hostname": r.get("name") or r.get("longName") or r.get("id"),
                "ip": primary_ip,
                "ip_all": ",".join(all_ips) if all_ips else None,
                "status": status,
                "group_name": r.get("deviceCategory")
                or r.get("deviceFamily")
                or r.get("systemLocation"),
                "last_seen": datetime.now(timezone.utc),
                "raw_payload": r,
            })
        return hosts

    def _fetch_incidents(self) -> list[dict]:
        """Fetch all open incidents using the proven envelope format."""
        rows: list[dict] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(_MAX_PAGES):
            envelope = _build_incident_envelope(offset, _PAGE_SIZE)
            raw = self._soap_post(
                "/IncidentBeanService/IncidentBean", envelope
            )
            page = self._parse_items(raw)
            new = 0
            for inc in page:
                key = inc.get("uuid") or inc.get("id") or repr(sorted(inc.items()))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(inc)
                new += 1
            self.logger.debug(
                "incidents page: %d returned, %d new, %d total",
                len(page), new, len(rows),
            )
            if len(page) < _PAGE_SIZE or (new == 0 and len(page) > 0):
                break
            offset += _PAGE_SIZE
        self.logger.info("fetched %d open incidents", len(rows))
        return rows

    def collect_alerts(self) -> list[dict]:
        if self.settings.mock_mode:
            return mock_data.mock_nnmi_alerts(self.instance)

        # Best-effort: never let an incident-fetch problem drop the node data.
        try:
            records = self._fetch_incidents()
        except (CollectorError, Exception) as exc:
            self.logger.warning("incident fetch failed: %s", exc)
            self.notes = f"Incidents unavailable: {exc}"
            return []

        alerts: list[dict] = []
        for r in records:
            # Strip com.hp.nms.incident.* prefixes from enum values
            # (severity is bare CRITICAL/MAJOR/etc, but lifecycle/priority
            # carry the prefix).
            self._strip_nnmi_prefixes(r)

            # Skip closed incidents that slipped through if the server
            # ignored the lifecycle filter.
            lc = (r.get("lifecycleState") or "").upper()
            if lc == "CLOSED":
                continue

            sev = normalize_nnmi_severity(r.get("severity"))
            started = self._parse_epoch_millis(
                r.get("firstOccurrenceTime") or r.get("originOccurrenceTime")
            )
            title = (
                r.get("formattedMessage")
                or r.get("name")
                or r.get("message")
                or "NNMi incident"
            )
            alerts.append(
                {
                    "external_id": r.get("id") or r.get("uuid"),
                    "host_hostname": r.get("sourceNodeLongName")
                    or r.get("sourceNodeName")
                    or r.get("sourceName")
                    or r.get("sourceObjectName"),
                    "severity_int": sev,
                    "severity_label": nnmi_severity_label(r.get("severity")),
                    "title": title,
                    "started_at": started,
                    "raw_payload": r,
                }
            )
        return alerts

    @staticmethod
    def _strip_nnmi_prefixes(record: dict) -> None:
        """Strip ``com.hp.nms.incident.*`` enum prefixes in-place.

        NNMi returns lifecycle/priority/category/family values like
        ``com.hp.nms.incident.lifecycle.InProgress`` — keep only the
        trailing segment (``InProgress``).  Severity is already bare.
        """
        for k, v in record.items():
            if isinstance(v, str) and v.startswith("com.hp.nms.incident."):
                record[k] = v.rsplit(".", 1)[-1]

    @staticmethod
    def _parse_epoch_millis(value: str | None) -> datetime | None:
        """Parse an NNMi epoch-millis timestamp string into a datetime."""
        if not value:
            return None
        try:
            return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
        except (ValueError, TypeError):
            return None
