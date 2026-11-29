"""Korean boundary diagnostics: run1-teacher and count-patcher boundaries by UTF-8 role, character class and context.

Uses the label set's validation chunks and the deployed count path (package C++ adapter over the LMDB counts).
Descriptive counts and rates only; no criterion. Totals are compared with the fit report as a consistency control.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import unicodedata

from phdq_blt_cache.blt_patcher import CountPatcherAdapter
from phdq_blt_cache.count_patcher import BoundaryRule, CountConfig
from phdq_blt_cache.lmdb_counts import LMDBCountTable
from scripts.benchmark_cpp_count_patcher import build_native
from scripts.patcher_preflight import file_hash


WHITESPACE = {"space": " \t", "newline": "\n\r"}


def character_class(character):
    code = ord(character)
    if 0xAC00 <= code <= 0xD7A3:
        return "hangul"
    if 0x1100 <= code <= 0x11FF or 0x3130 <= code <= 0x318F or 0xA960 <= code <= 0xA97F or 0xD7B0 <= code <= 0xD7FF:
        return "jamo"
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0xF900 <= code <= 0xFAFF:
        return "hanja"
    for name, members in WHITESPACE.items():
        if character in members:
            return name
    if "0" <= character <= "9":
        return "digit"
    if character.isascii() and character.isalpha() or 0xC0 <= code <= 0x24F and character.isalpha():
        return "latin"
    if unicodedata.category(character)[0] in "PS":
        return "punct"
    return "other"


def byte_roles(raw):
    """Per byte (character class, byte index in its character); bytes of characters cut by the chunk are 'partial'."""
    roles, index = [], 0
    while index < len(raw):
        lead = raw[index]
        size = 1 if lead < 0x80 else 2 if 0xC2 <= lead <= 0xDF else 3 if 0xE0 <= lead <= 0xEF else 4 if 0xF0 <= lead <= 0xF4 else 0
        piece = raw[index:index + size] if size else b""
        try:
            character = piece.decode("utf-8") if size and len(piece) == size else None
        except UnicodeDecodeError:
            character = None
        if character is None:
            roles.append(("partial", 0))
            index += 1
            continue
        kind = character_class(character)
        roles.extend((kind, position) for position in range(size))
        index += size
    return roles


def position_categories(token_ids):
    """Category keys for each evaluated boundary position 2..len(token_ids) (the last one is the virtual next slot)."""
    raw = bytes(int(value) - 4 for value in token_ids[1:])
    roles = byte_roles(raw)
    categories = []
    for offset in range(2, len(token_ids) + 1):
        if offset == len(token_ids):
            categories.append(("virtual_next", "virtual_next"))
            continue
        kind, position = roles[offset - 1]
        if kind == "partial":
            categories.append(("partial", "partial"))
            continue
        role = f"{kind}:start" if position == 0 else f"{kind}:byte{position + 1}"
        if position:
            context = "inside_character"
        else:
            previous = roles[offset - 2][0]
            context = ("after_whitespace" if previous in WHITESPACE else "after_punct" if previous == "punct"
                       else "after_partial" if previous == "partial" else "same_class" if previous == kind
                       else "class_change")
        categories.append((role, context))
    return categories


def boundary_flags(lengths, input_length):
    flags, offset = [False] * (input_length + 1), 0
    for length in lengths:
        if 2 <= offset <= input_length:
            flags[offset] = True
        offset += length
    if offset != input_length + 1:
        raise ValueError("Patch lengths must cover the virtual next-byte slot")
    return flags


def summarize(counts):
    rows = {}
    for key, values in sorted(counts.items()):
        tp, fp, fn, positions = values["tp"], values["fp"], values["fn"], values["positions"]
        teacher, candidate = tp + fn, tp + fp
        rows[key] = {"positions": positions, "tp": tp, "fp": fp, "fn": fn, "tn": values["tn"],
                     "teacher_boundaries": teacher, "candidate_boundaries": candidate,
                     "teacher_rate": teacher / positions, "candidate_rate": candidate / positions,
                     "precision": tp / candidate if candidate else None, "recall": tp / teacher if teacher else None,
                     "f1": 2 * tp / (teacher + candidate) if teacher + candidate else None,
                     "teacher_entropy_mean": values["entropy_sum"] / positions}
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fit-report", "label-report", "labels-directory", "background", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--thresholds", default="", help="Extra count thresholds besides the fitted one")
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    import numpy as np
    import torch

    fitted = json.loads(args.fit_report.read_text())
    labels = json.loads(args.label_report.read_text())
    if fitted["label_report_sha256"] != file_hash(args.label_report) or labels["status"] != "generated":
        raise ValueError("Fit and label reports differ")
    manifest = json.loads((args.labels_directory / "validation_manifest.json").read_text())
    if manifest["contract_sha256"] != labels["contract_sha256"]:
        raise ValueError("Validation label contract differs")
    thresholds = [fitted["selected_rule"]["threshold"]] + [float(value) for value in args.thresholds.split(",") if value]
    trials = {trial["threshold"]: trial for trial in fitted["threshold_trials"]}
    config = CountConfig(**fitted["count_config"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    _, command, library = build_native(args.output.parent / f"native-{args.output.stem}")
    counts = {threshold: {"role": defaultdict(Counter), "context": defaultdict(Counter)} for threshold in thresholds}
    totals = {threshold: Counter() for threshold in thresholds}
    started = datetime.now(timezone.utc).isoformat()
    with LMDBCountTable(args.background) as background, torch.inference_mode():
        if background.config != config or background.metadata["source_report_sha256"] != fitted["background_report_sha256"]:
            raise ValueError("Fitted background and LMDB differ")
        adapters = {threshold: CountPatcherAdapter(config, BoundaryRule(**{**fitted["selected_rule"], "threshold": threshold}),
                                                   background, backend="cpp", native_library=library)
                    for threshold in thresholds}
        for record in manifest["chunks"]:
            path = args.labels_directory / record["file"]
            if file_hash(path) != record["file_sha256"]:
                raise ValueError(f"Label chunk changed: {path}")
            with np.load(path, allow_pickle=False) as archive:
                if str(archive["contract_sha256"]) != labels["contract_sha256"]:
                    raise ValueError(f"Label chunk contract differs: {path}")
                token_ids, teacher, entropy = archive["input_ids"].astype(np.int64), archive["labels"], archive["entropy"]
            categories = position_categories(token_ids)
            ids = torch.as_tensor(token_ids).unsqueeze(0)
            for threshold, adapter in adapters.items():
                adapter.reset()
                candidate = boundary_flags(adapter.patch_lengths(ids)[0].tolist(), len(token_ids))
                for offset, (role, context) in zip(range(2, len(token_ids) + 1), categories):
                    truth, guess = bool(teacher[offset]), candidate[offset]
                    outcome = "tp" if truth and guess else "fp" if guess else "fn" if truth else "tn"
                    for key, table in ((role, counts[threshold]["role"]), (context, counts[threshold]["context"])):
                        table[key]["positions"] += 1
                        table[key][outcome] += 1
                        table[key]["entropy_sum"] += float(entropy[offset])
                    totals[threshold][outcome] += 1
    report = {"status": "completed", "started_at_utc": started, "finished_at_utc": datetime.now(timezone.utc).isoformat(),
              "scope": "Validation label chunks (BOS + up to 2047 bytes), positions 2..n with the virtual next slot; descriptive only",
              "teacher_patcher": labels["contract"]["teacher_patcher"], "fitted_rule": fitted["selected_rule"],
              "sources": {str(path): file_hash(path) for path in (args.fit_report, args.label_report,
                                                                   args.labels_directory / "validation_manifest.json")},
              "library_sha256": file_hash(library), "build_command": command, "chunks": len(manifest["chunks"]),
              "definitions": {"role": "UTF-8 character class and byte index of the byte that would start the patch",
                              "context": "For character starts, the class of the preceding character; inside_character for continuation bytes",
                              "partial": "Bytes of a character cut by the 2047-byte chunk edge",
                              "entropy": "Teacher entropy (nats) at the position, mean over positions"},
              "thresholds": {}}
    for threshold in thresholds:
        total = totals[threshold]
        reference = fitted["validation"] if threshold == fitted["selected_rule"]["threshold"] else trials.get(threshold)
        report["thresholds"][str(threshold)] = {
            "totals": {key: total[key] for key in ("tp", "fp", "fn", "tn")},
            "fit_report_counts": None if reference is None else {key: reference[key] for key in ("tp", "fp", "fn")},
            "matches_fit_report": None if reference is None else all(total[key] == reference[key] for key in ("tp", "fp", "fn")),
            "by_role": summarize(counts[threshold]["role"]), "by_context": summarize(counts[threshold]["context"])}
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    for threshold, details in report["thresholds"].items():
        print(json.dumps({"threshold": threshold, "totals": details["totals"], "matches_fit_report": details["matches_fit_report"]}))


if __name__ == "__main__":
    main()
