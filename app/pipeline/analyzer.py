"""ANALYZE stage: static analysis only, no AI.

Walks the module once per file, parses it with the right parser, and hands the
parsed artefact to every applicable rule. The analyzer knows nothing about
individual Odoo versions -- all of that lives in ``app/kb``.

Nothing here executes or imports the uploaded module. Python is read with
``ast``, XML with ``lxml``, the manifest with ``ast.literal_eval``, and JS/CSV as
text. A file that fails to parse becomes a finding rather than an exception, so
one broken file cannot abort the run.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree

from app.config import plan_hops
from app.kb import detectors as helpers
from app.kb.rules import AnalysisContext, RawFinding, Rule, RuleRegistry, load_rules
from app.models import Confidence, Detector, Finding, FindingStatus

MANIFEST_FILENAME = "__manifest__.py"

#: Security CSVs the CSV rules apply to.
ACCESS_CSV_NAMES = ("ir.model.access.csv", "ir.rule.csv")

#: Extensions the analyzer knows how to parse, by detector kind.
PYTHON_SUFFIXES = (".py",)
XML_SUFFIXES = (".xml",)
JS_SUFFIXES = (".js",)
CSV_SUFFIXES = (".csv",)


@dataclass
class AnalysisResult:
    """Everything the ANALYZE stage produces."""

    findings: list[Finding] = field(default_factory=list)
    #: Model technical names the module declares, for downstream stages.
    declared_models: frozenset[str] = frozenset()
    #: Files that could not be parsed, as ``{path: reason}``.
    unparsable: dict[str, str] = field(default_factory=dict)
    #: Rules that were applicable to this migration, for the report.
    applied_rule_ids: tuple[str, ...] = ()

    @property
    def needs_review_count(self) -> int:
        """How many findings a human must look at."""
        return sum(
            1 for f in self.findings if f.status is FindingStatus.NEEDS_REVIEW
        )


class ModuleAnalyzer:
    """Runs the knowledge base over one extracted module tree."""

    def __init__(self, registry: RuleRegistry | None = None) -> None:
        self._registry = registry or load_rules()

    # -- entry point ------------------------------------------------------------

    def analyze(
        self,
        module_root: Path,
        *,
        module_name: str,
        source_version: str,
        target_version: str,
    ) -> AnalysisResult:
        """Analyse the module at ``module_root`` for the given migration."""
        files = self._module_files(module_root)
        declared_models = self._collect_declared_models(module_root, files)

        context = AnalysisContext(
            module_name=module_name,
            source_version=source_version,
            target_version=target_version,
            hops=plan_hops(source_version, target_version),
            files=files,
            declared_models=declared_models,
        )

        result = AnalysisResult(
            declared_models=declared_models,
            applied_rule_ids=tuple(r.id for r in self._registry.for_context(context)),
        )

        for rel_path in files:
            self._analyze_file(module_root, rel_path, context, result)

        # Deterministic order so reports and tests are stable.
        result.findings.sort(
            key=lambda f: (f.file_path, f.line_start or 0, f.kb_rule_id or "")
        )
        return result

    # -- per-file dispatch ------------------------------------------------------

    def _analyze_file(
        self,
        module_root: Path,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
    ) -> None:
        suffix = Path(rel_path).suffix.lower()
        name = Path(rel_path).name

        if name == MANIFEST_FILENAME:
            self._analyze_manifest(module_root, rel_path, context, result)
            return
        if suffix in PYTHON_SUFFIXES:
            self._analyze_python(module_root, rel_path, context, result)
        elif suffix in XML_SUFFIXES:
            self._analyze_xml(module_root, rel_path, context, result)
        elif suffix in JS_SUFFIXES:
            self._analyze_text(module_root, rel_path, context, result, Detector.JS)
        elif suffix in CSV_SUFFIXES and name in ACCESS_CSV_NAMES:
            self._analyze_text(module_root, rel_path, context, result, Detector.CSV)

    def _analyze_manifest(
        self,
        module_root: Path,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
    ) -> None:
        source = self._read(module_root / rel_path)
        manifest = self._parse_manifest(source)
        if manifest is None:
            result.unparsable[rel_path] = "manifest is not a literal dict"
            result.findings.append(
                self._parse_failure_finding(
                    rel_path,
                    Detector.MANIFEST,
                    "__manifest__.py could not be read as a literal dict. Odoo "
                    "evaluates it literally, so it must not contain code.",
                )
            )
            return
        self._run_rules(Detector.MANIFEST, manifest, source, rel_path, context, result)

        # The manifest is also Python, so AST rules apply to it too.
        tree = self._parse_python(source)
        if tree is not None:
            self._run_rules(Detector.AST, tree, source, rel_path, context, result)

    def _analyze_python(
        self,
        module_root: Path,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
    ) -> None:
        source = self._read(module_root / rel_path)
        tree = self._parse_python(source)
        if tree is None:
            result.unparsable[rel_path] = "syntax error"
            result.findings.append(
                self._parse_failure_finding(
                    rel_path,
                    Detector.AST,
                    "This file is not valid Python 3 and could not be analysed.",
                )
            )
            return
        self._run_rules(Detector.AST, tree, source, rel_path, context, result)

    def _analyze_xml(
        self,
        module_root: Path,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
    ) -> None:
        raw = (module_root / rel_path).read_bytes()
        root = self._parse_xml(raw)
        if root is None:
            result.unparsable[rel_path] = "not well-formed XML"
            result.findings.append(
                self._parse_failure_finding(
                    rel_path,
                    Detector.XML,
                    "This file is not well-formed XML and could not be analysed.",
                )
            )
            return
        source = raw.decode("utf-8", errors="replace")
        self._run_rules(Detector.XML, root, source, rel_path, context, result)

    def _analyze_text(
        self,
        module_root: Path,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
        detector: Detector,
    ) -> None:
        source = self._read(module_root / rel_path)
        self._run_rules(detector, source, source, rel_path, context, result)

    # -- rule execution ---------------------------------------------------------

    def _run_rules(
        self,
        detector: Detector,
        parsed: object,
        source: str,
        rel_path: str,
        context: AnalysisContext,
        result: AnalysisResult,
    ) -> None:
        for rule in self._registry.for_detector(detector, context):
            try:
                raw_findings = list(rule.detect(parsed, source, context))
            except Exception as exc:  # a bad rule must not sink the run
                result.findings.append(
                    self._rule_error_finding(rule, rel_path, exc)
                )
                continue
            for raw in raw_findings:
                result.findings.append(self._to_finding(rule, rel_path, raw))

    def _to_finding(self, rule: Rule, rel_path: str, raw: RawFinding) -> Finding:
        """Turn a detector's ``RawFinding`` into a persistable ``Finding``.

        A rule with no mechanical fix, or one flagged ``always_review``, is marked
        ``NEEDS_REVIEW`` up front. The transformer may promote a finding to
        ``AUTO_FIXED``, but nothing here ever claims a fix that has not happened.
        """
        needs_review = rule.always_review or rule.confidence is Confidence.REVIEW
        return Finding(
            file_path=rel_path,
            line_start=raw.line_start,
            line_end=raw.line_end,
            category=rule.category,
            detector=rule.detector,
            confidence=rule.confidence,
            kb_rule_id=rule.id,
            message=raw.message or rule.message or rule.pattern_description,
            snippet=raw.snippet,
            status=(
                FindingStatus.NEEDS_REVIEW if needs_review else FindingStatus.PENDING
            ),
            review_reason=(
                "Not provable by a module install; needs a human."
                if rule.always_review
                else None
            ),
        )

    @staticmethod
    def _parse_failure_finding(
        rel_path: str, detector: Detector, message: str
    ) -> Finding:
        return Finding(
            file_path=rel_path,
            category="unparsable_file",
            detector=detector,
            confidence=Confidence.REVIEW,
            kb_rule_id=None,
            message=message,
            status=FindingStatus.NEEDS_REVIEW,
            review_reason="The file could not be parsed, so no rule could run on it.",
        )

    @staticmethod
    def _rule_error_finding(rule: Rule, rel_path: str, exc: Exception) -> Finding:
        return Finding(
            file_path=rel_path,
            category="analyzer_error",
            detector=rule.detector,
            confidence=Confidence.REVIEW,
            kb_rule_id=rule.id,
            message=(
                f"Rule {rule.id} failed while analysing this file: "
                f"{type(exc).__name__}: {exc}"
            ),
            status=FindingStatus.NEEDS_REVIEW,
            review_reason="An analyzer rule errored; this file was not fully checked.",
        )

    # -- parsing helpers --------------------------------------------------------

    @staticmethod
    def _read(path: Path) -> str:
        return path.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _parse_python(source: str) -> ast.Module | None:
        try:
            return ast.parse(source)
        except SyntaxError:
            return None

    @staticmethod
    def _parse_xml(raw: bytes) -> etree._Element | None:
        # resolve_entities=False blocks entity-expansion attacks; no_network
        # stops a DTD reference from making an outbound request.
        parser = etree.XMLParser(
            resolve_entities=False, no_network=True, recover=False, huge_tree=False
        )
        try:
            return etree.fromstring(raw, parser=parser)
        except etree.XMLSyntaxError:
            return None

    @staticmethod
    def _parse_manifest(source: str) -> dict | None:
        """Evaluate a manifest without executing it.

        Odoo reads manifests with ``ast.literal_eval``, so anything valid here is
        a literal. Uploaded code is untrusted; this must never become ``exec``.
        """
        try:
            tree = ast.parse(source, mode="exec")
        except SyntaxError:
            return None
        for node in reversed(tree.body):
            if isinstance(node, ast.Expr):
                try:
                    value = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    return None
                return value if isinstance(value, dict) else None
        return None

    # -- module scanning --------------------------------------------------------

    @staticmethod
    def _module_files(module_root: Path) -> tuple[str, ...]:
        """Module-relative POSIX paths of every file, sorted."""
        return tuple(
            sorted(
                path.relative_to(module_root).as_posix()
                for path in module_root.rglob("*")
                if path.is_file()
            )
        )

    def _collect_declared_models(
        self, module_root: Path, files: tuple[str, ...]
    ) -> frozenset[str]:
        """Model names declared across the module's Python files.

        Gathered before rules run so cross-file rules -- the security CSV check
        in particular -- can tell a dangling model reference from a legitimate
        one.
        """
        found: set[str] = set()
        for rel_path in files:
            if Path(rel_path).suffix.lower() not in PYTHON_SUFFIXES:
                continue
            tree = self._parse_python(self._read(module_root / rel_path))
            if tree is not None:
                found |= helpers.model_names(tree)
        return frozenset(found)


def analyze_module(
    module_root: Path,
    *,
    module_name: str,
    source_version: str,
    target_version: str,
    registry: RuleRegistry | None = None,
) -> AnalysisResult:
    """Convenience wrapper around :class:`ModuleAnalyzer`."""
    return ModuleAnalyzer(registry).analyze(
        module_root,
        module_name=module_name,
        source_version=source_version,
        target_version=target_version,
    )
