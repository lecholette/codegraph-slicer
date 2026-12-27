"""Deterministic personalized PageRank and one skeleton per indexed file."""

import json

from .ast_extractor import CodeGraphError
from .slicer import InvalidBudgetError, _with_output_tokens, tokens_for_length


class UnknownSeedError(CodeGraphError):
    pass


_TLD_PREFIXES = frozenset({"com", "org", "net", "io", "edu", "gov"})


def _ns_and_subpkg(module: str) -> tuple[str, str]:
    parts = module.split(".")
    if len(parts) >= 2 and parts[0] in _TLD_PREFIXES:
        ns = f"{parts[0]}.{parts[1]}"
        sub = f"{ns}.{parts[2]}" if len(parts) >= 4 else ns
        return ns, sub
    ns = parts[0] if len(parts) >= 2 else ""
    sub = f"{ns}.{parts[1]}" if len(parts) >= 3 else ns
    return ns, sub


def _unseeded_personalization(store, nodes: list[str]) -> dict[str, float]:
    ns_nodes: dict[str, list[str]] = {}
    ns_subs: dict[str, set[str]] = {}
    for row in store.rows("SELECT symbol_id, module FROM symbols"):
        ns, sub = _ns_and_subpkg(str(row["module"]))
        ns_nodes.setdefault(ns, []).append(str(row["symbol_id"]))
        ns_subs.setdefault(ns, set()).add(sub)
    if len(ns_nodes) <= 1:
        return {n: 1.0 / len(nodes) for n in nodes}
    ns_weights = {ns: float(len(ns_subs[ns]) ** 2) for ns in ns_nodes}
    total_w = sum(ns_weights.values())
    pers: dict[str, float] = {}
    for ns, sids in ns_nodes.items():
        per_node = (ns_weights[ns] / total_w) / len(sids)
        for sid in sids:
            pers[sid] = per_node
    return pers


def _resolve_seed_nodes(store, all_seeds: tuple) -> set[str]:
    seed_nodes: set[str] = set()
    for seed in all_seeds:
        found = store.rows(
            "SELECT symbol_id FROM symbols WHERE module=? OR file_path=? OR symbol_id=?",
            (seed, seed, seed),
        )
        if not found:
            raise UnknownSeedError(seed)
        seed_nodes.update(row["symbol_id"] for row in found)
    return seed_nodes


def _build_rank_graph(store, nodes: list[str]) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {node: set() for node in nodes}
    for edge in store.rows("""SELECT source_id,target_id FROM edges
            WHERE kind IN ('CALLS','IMPORTS','USES_TYPE','INHERITS','DEFINES')"""):
        if edge["source_id"] in graph and edge["target_id"] in graph:
            graph[edge["source_id"]].add(edge["target_id"])
    return graph


def _iterate_pagerank(
    nodes: list[str],
    graph: dict[str, set[str]],
    personalization: dict[str, float],
    alpha: float,
    iterations: int,
) -> dict[str, float]:
    scores = personalization.copy()
    for _ in range(iterations):
        dangling = sum(scores[n] for n in nodes if not graph[n])
        new = {n: (1 - alpha + alpha * dangling) * personalization[n] for n in nodes}
        for source in nodes:
            for target in sorted(graph[source]):
                new[target] += alpha * scores[source] / len(graph[source])
        if max(abs(new[n] - scores[n]) for n in nodes) < 1e-7:
            return new
        scores = new
    return scores


def rank(
    store,
    seeds=(),
    alpha=0.85,
    iterations=40,
    *,
    seed_paths=(),
    seed_modules=(),
    seed_symbols=(),
):
    nodes = sorted(
        row["symbol_id"] for row in store.rows("SELECT symbol_id FROM symbols")
    )
    graph = _build_rank_graph(store, nodes)
    seed_nodes = _resolve_seed_nodes(store, (*seeds, *seed_paths, *seed_modules, *seed_symbols))
    if not nodes:
        return {}
    personalization = (
        {n: 1 / len(seed_nodes) if n in seed_nodes else 0 for n in nodes}
        if seed_nodes
        else _unseeded_personalization(store, nodes)
    )
    scores = _iterate_pagerank(nodes, graph, personalization, alpha, iterations)
    return dict(sorted(scores.items(), key=lambda pair: (-pair[1], pair[0])))


def build_repo_map(
    store, seeds=(), max_tokens=2000, *, seed_paths=(), seed_modules=(),
    render_estimator=None,
):
    if (
        not isinstance(max_tokens, int)
        or isinstance(max_tokens, bool)
        or max_tokens <= 0
    ):
        raise InvalidBudgetError("max_tokens must be a positive integer")
    with store.read_snapshot():
        return _build_repo_map_in_snapshot(
            store,
            seeds=seeds,
            max_tokens=max_tokens,
            seed_paths=seed_paths,
            seed_modules=seed_modules,
            render_estimator=render_estimator,
        )


def _build_repo_map_in_snapshot(
    store, seeds=(), max_tokens=2000, *, seed_paths=(), seed_modules=(),
    render_estimator=None,
):
    scores = rank(store, seeds, seed_paths=seed_paths, seed_modules=seed_modules)
    by_path = {row["path"]: row for row in store.rows("SELECT * FROM files")}
    symbols = {
        row["symbol_id"]: row
        for row in store.rows("SELECT symbol_id,file_path FROM symbols")
    }
    file_scores = {path: 0.0 for path in by_path}
    for sid, score in scores.items():
        file_scores[symbols[sid]["file_path"]] += score
    seeded = bool(seeds or seed_paths or seed_modules)
    if seeded:
        file_scores = {path: score for path, score in file_scores.items() if score != 0}
    output = []
    total_files = len(by_path)
    ranked_paths = sorted(file_scores, key=lambda p: (-file_scores[p], p))
    top_file = ranked_paths[0] if ranked_paths else None

    def result(items, top_file_omitted=None):
        payload = {"tokens": 0, "items": items}
        omitted = total_files - len(items)
        if omitted:
            payload["omitted"] = {"files": omitted}
            payload["retrieve_details"] = "rerun with --max-tokens N"
        if top_file_omitted is not None:
            payload["top_file_omitted"] = top_file_omitted
        return _with_output_tokens(payload, render_estimator)

    complete_items = [
        {
            "symbol": by_path[path]["module"] + ":",
            "path": path,
            "text": f"{path}:1\n{by_path[path]['skeleton']}",
        }
        for path in ranked_paths
    ]
    # The default JSON representation is additive: each item is encoded once,
    # then candidate prefixes are measured from character counts. Keep the
    # general estimator path below for callers with arbitrary renderers.
    map_estimator = render_estimator if hasattr(render_estimator, "estimate_map") else None
    if render_estimator is None or map_estimator is not None:
        item_costs = (
            [map_estimator.item_cost(item) for item in complete_items]
            if map_estimator is not None
            else [
                len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
                for item in complete_items
            ]
        )

        def estimate_cost(item_cost, count, top_file_omitted=None):
            if map_estimator is not None:
                return map_estimator.estimate_map(
                    item_cost, count, total_files - count, top_file_omitted
                )
            # Match compact JSON key ordering and escaping exactly, including
            # the token and omitted-count digit transitions and final newline.
            size = (
                len('{"tokens":') + len(",\"items\":[")
                + item_cost + max(0, count - 1)
                + len("]}")
            )
            omitted = total_files - count
            if omitted:
                size += (
                    len(',"omitted":{"files":') + len(str(omitted))
                    + len('},"retrieve_details":"rerun with --max-tokens N"')
                )
            if top_file_omitted is not None:
                size += len(',"top_file_omitted":') + len(json.dumps(
                    top_file_omitted, ensure_ascii=False, separators=(",", ":")
                ))
            # json output has one printed newline. rendered_tokens' integer
            # arithmetic includes it without constructing the output string.
            tokens = 0
            while True:
                estimate = tokens_for_length(size + len(str(tokens)) + 1)
                if estimate == tokens:
                    return estimate
                tokens = estimate

        complete_cost = sum(item_costs)
        complete_count = len(complete_items)
        complete_tokens = estimate_cost(complete_cost, complete_count)
        if complete_tokens <= max_tokens:
            return result(complete_items)
        selected = []
        selected_cost = 0
        skipped_top = None
        for index, item_cost in enumerate(item_costs):
            candidate_count = len(selected) + 1
            if estimate_cost(selected_cost + item_cost, candidate_count, skipped_top) <= max_tokens:
                selected.append(complete_items[index])
                selected_cost += item_cost
            elif seeded and index == 0:
                # Iterate because the max_tokens field contributes to the output it describes.
                threshold = estimate_cost(item_cost, 1)
                for _ in range(4):
                    candidate = {"path": top_file, "max_tokens": threshold}
                    updated = estimate_cost(item_cost, 1, candidate)
                    if updated == threshold:
                        break
                    threshold = updated
                skipped_top = {"path": top_file, "max_tokens": threshold}
        final = result(selected, skipped_top)
        if final["tokens"] > max_tokens:
            raise InvalidBudgetError(
                f"map omission metadata requires {final['tokens']} tokens; budget is {max_tokens}"
            )
        return final

    complete = result(complete_items)
    if complete["tokens"] <= max_tokens:
        return complete
    skipped_top = None
    for index, item in enumerate(complete_items):
        output.append(item)
        if result(output, skipped_top)["tokens"] > max_tokens:
            output.pop()
            if seeded and index == 0:
                threshold = result([item])["tokens"]
                for _ in range(4):
                    candidate = {"path": top_file, "max_tokens": threshold}
                    updated = result([item], candidate)["tokens"]
                    if updated == threshold:
                        break
                    threshold = updated
                skipped_top = {"path": top_file, "max_tokens": threshold}
    final = result(output, skipped_top)
    if final["tokens"] > max_tokens:
        raise InvalidBudgetError(
            f"map omission metadata requires {final['tokens']} tokens; budget is {max_tokens}"
        )
    return final


def build_repo_outline(
    store, seeds=(), max_tokens=2000, *, seed_paths=(), seed_modules=(),
    render_estimator=None,
):
    """Build a versioned, bounded entity outline with local file IDs."""
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
        raise InvalidBudgetError("max_tokens must be a positive integer")
    with store.read_snapshot():
        return _build_repo_outline_in_snapshot(
            store,
            seeds=seeds,
            max_tokens=max_tokens,
            seed_paths=seed_paths,
            seed_modules=seed_modules,
            render_estimator=render_estimator,
        )


def _build_repo_outline_in_snapshot(
    store, seeds=(), max_tokens=2000, *, seed_paths=(), seed_modules=(),
    render_estimator=None,
):
    return _OutlineBuilder(
        store, seeds, max_tokens, seed_paths, seed_modules, render_estimator
    ).build()


class _OutlineBuilder:
    """Builds a bounded repository outline using cached costs."""

    def __init__(self, store, seeds, max_tokens, seed_paths, seed_modules, render_estimator):
        self.store = store
        self.max_tokens = max_tokens
        self.render_estimator = render_estimator
        self.selected_empty_files = set()
        self._load_graph(seeds, seed_paths, seed_modules)
        self._assign_ids_and_entities()
        self._load_edges()
        self._build_costs()
        self._build_ordered_entities()

    @staticmethod
    def compact(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def _load_graph(self, seeds, seed_paths, seed_modules):
        self.files = {row["path"]: row for row in self.store.rows("SELECT * FROM files")}
        self.symbol_rows = self.store.rows(
            "SELECT symbol_id,file_path,qualname,kind,start_line,signature FROM symbols "
            "ORDER BY file_path,start_line,symbol_id"
        )
        seeds = tuple(seeds)
        seed_paths = tuple(seed_paths)
        seed_modules = tuple(seed_modules)
        self.all_seeds = (*seeds, *seed_paths, *seed_modules)
        score_by_symbol = rank(
            self.store, seeds, seed_paths=seed_paths, seed_modules=seed_modules
        )
        self.file_scores = {path: 0.0 for path in self.files}
        self.file_by_symbol = {row["symbol_id"]: row["file_path"] for row in self.symbol_rows}
        self.rows_by_path = {path: [] for path in self.files}
        for row in self.symbol_rows:
            self.rows_by_path[row["file_path"]].append(row)
        for symbol_id, score in score_by_symbol.items():
            self.file_scores[self.file_by_symbol[symbol_id]] += score
        self.all_paths = sorted(
            self.file_scores, key=lambda path: (-self.file_scores[path], path)
        )
        self.seeded = bool(self.all_seeds)
        self.candidate_paths = [
            path for path in self.all_paths
            if not self.seeded or self.file_scores[path] != 0
        ]
        self.candidate_path_set = set(self.candidate_paths)
        self._load_seed_orders()

    def _load_seed_orders(self):
        seed_order_by_symbol = {}
        for seed_order, seed in enumerate(self.all_seeds):
            for row in self.store.rows(
                "SELECT symbol_id FROM symbols WHERE module=? OR file_path=?", (seed, seed)
            ):
                seed_order_by_symbol.setdefault(row["symbol_id"], seed_order)
        self.seed_order_by_symbol = seed_order_by_symbol
        self.seed_ids = set(seed_order_by_symbol)
        self.seed_file_paths = {
            self.file_by_symbol[symbol_id] for symbol_id in self.seed_ids
        }
        seed_order_by_file = {}
        for symbol_id, seed_order in seed_order_by_symbol.items():
            path = self.file_by_symbol[symbol_id]
            seed_order_by_file[path] = min(
                seed_order_by_file.get(path, seed_order), seed_order
            )
        self.seed_order_by_file = seed_order_by_file
        self._rank_paths()
        self._rank_symbols()

    def _rank_paths(self):
        self.ranked_paths = sorted(
            self.candidate_paths,
            key=lambda path: (
                0 if path in self.seed_file_paths else 1,
                self.seed_order_by_file.get(path, len(self.all_seeds)),
                -self.file_scores[path], path,
            ),
        )
        self.ranked_path_set = set(self.ranked_paths)

    def _rank_symbols(self):
        seed_order = self.seed_order_by_symbol
        seed_default = len(self.all_seeds)
        self.ranked_symbols = sorted(self.symbol_rows, key=lambda row: (
            0 if row["symbol_id"] in seed_order else 1,
            seed_order.get(row["symbol_id"], seed_default),
            -self.file_scores.get(row["file_path"], 0.0), row["file_path"],
            row["start_line"], row["symbol_id"],
        ))

    def _assign_ids_and_entities(self):
        self.ids = {}
        self.file_ids = {
            path: f"f{index:04d}" for index, path in enumerate(self.all_paths, 1)
        }
        self.entities = {}
        self.entity_by_symbol = {}
        for path in self.all_paths:
            self._build_path_entities(path)

    def _build_path_entities(self, path):
        rows = self.rows_by_path[path]
        self.ids[path] = {
            row["symbol_id"]: f"e{index:04d}" for index, row in enumerate(rows, 1)
        }
        seed_order = self.seed_order_by_symbol
        seed_default = len(self.all_seeds)
        display_rows = sorted(rows, key=lambda row: (
            0 if row["symbol_id"] in seed_order else 1,
            seed_order.get(row["symbol_id"], seed_default),
            row["start_line"], row["symbol_id"],
        ))
        entities = [
            {
                "id": self.ids[path][row["symbol_id"]],
                "name": row["qualname"].rsplit(".", 1)[-1],
                "kind": row["kind"],
                "signature": row["signature"],
                "line": row["start_line"],
            }
            for row in display_rows
        ]
        self.entities[path] = entities
        entities_by_id = {entity["id"]: entity for entity in entities}
        for row in display_rows:
            self.entity_by_symbol[row["symbol_id"]] = entities_by_id[
                self.ids[path][row["symbol_id"]]
            ]

    def _load_edges(self):
        edge_rows = self.store.rows(
            "SELECT source_id,target_id,kind FROM edges WHERE kind IN "
            "('CALLS','IMPORTS','USES_TYPE','INHERITS','DEFINES') ORDER BY source_id,target_id,kind"
        )
        self.symbol_refs = {
            symbol_id: f"{self.file_ids[path]}:{self.ids[path][symbol_id]}"
            for path in self.all_paths for symbol_id in self.ids[path]
        }
        self.all_edges = []
        for edge in edge_rows:
            source_path = self.file_by_symbol.get(edge["source_id"])
            target_path = self.file_by_symbol.get(edge["target_id"])
            if source_path not in self.ids or target_path not in self.ids:
                continue
            if (
                source_path not in self.candidate_path_set
                or target_path not in self.candidate_path_set
            ):
                continue
            self.all_edges.append({
                "from": self.symbol_refs[edge["source_id"]],
                "to": self.symbol_refs[edge["target_id"]],
                "kind": edge["kind"],
            })

    def _build_costs(self):
        self.entity_costs = {
            (path, entity["id"]): len(self.compact(entity))
            for path in self.all_paths for entity in self.entities[path]
        }
        self.file_prefix_costs = {
            path: (
                len('{"id":') + len(self.compact(self.file_ids[path]))
                + len(',"path":') + len(self.compact(path))
                + len(',"entities":[')
            )
            for path in self.all_paths
        }
        self.edge_costs = {
            (edge["from"], edge["to"], edge["kind"]): len(self.compact(edge))
            for edge in self.all_edges
        }
        path_json_lens = {path: len(self.compact(path)) for path in self.all_paths}
        self.entity_entry_prefix_lens = {
            path: len('{"path":') + path_json_lens[path] + len(',"count":')
            for path in self.all_paths
        }
        self.file_entry_lens = {
            path: self.entity_entry_prefix_lens[path] + len("1") + len("}")
            for path in self.all_paths
        }
        self.entity_count_by_path = {
            path: len(self.entities[path]) for path in self.all_paths
        }

    def _build_ordered_entities(self):
        self.ordered_entities = [
            (row["file_path"], self.entity_by_symbol[row["symbol_id"]])
            for row in self.ranked_symbols
            if row["file_path"] in self.ranked_path_set
        ]

    def _uses_markdown_estimator(self):
        return self.render_estimator is not None and hasattr(
            self.render_estimator, "estimate_outline"
        )

    def _files_cost_and_refs(self, selected_pairs, empty_files):
        selected_refs = set()
        files_cost = 0
        file_count = 0
        for path in self.ranked_paths:
            selected_entities = [
                entity for entity in self.entities[path]
                if (path, entity["id"]) in selected_pairs
            ]
            if selected_entities:
                file_count += 1
                files_cost += (
                    self.file_prefix_costs[path]
                    + sum(
                        self.entity_costs[(path, entity["id"])]
                        for entity in selected_entities
                    )
                    + max(0, len(selected_entities) - 1) + len("]}")
                )
                selected_refs.update(
                    f"{self.file_ids[path]}:{entity['id']}" for entity in selected_entities
                )
            elif path in empty_files:
                file_count += 1
                files_cost += self.file_prefix_costs[path] + len("]}")
        files_cost += max(0, file_count - 1)
        return files_cost, selected_refs

    def _kept_edges_list(self, selected_refs):
        return [
            edge for edge in self.all_edges
            if edge["from"] in selected_refs and edge["to"] in selected_refs
        ]

    def _kept_edge_stats(self, selected_refs):
        kept_edge_count = 0
        edges_cost = 0
        for edge in self.all_edges:
            if edge["from"] in selected_refs and edge["to"] in selected_refs:
                kept_edge_count += 1
                edges_cost += self.edge_costs[
                    (edge["from"], edge["to"], edge["kind"])
                ]
        edges_cost += max(0, kept_edge_count - 1)
        return kept_edge_count, edges_cost

    def _assemble_omitted(
        self, skipped_files, skipped_entities, omitted_edge_count, omission_budget
    ):
        omitted = {}
        if skipped_files:
            omitted["files"] = skipped_files
        if skipped_entities:
            omitted["entities"] = skipped_entities
        if omitted_edge_count:
            omitted["edges"] = omitted_edge_count
        if omitted and omission_budget is not None:
            omitted["max_tokens"] = omission_budget
        return omitted

    def _omitted_for(
        self, selected_pairs, empty_files, kept_edge_count, omission_budget
    ):
        skipped_files = []
        skipped_entities = []
        for path in self.ranked_paths:
            selected_count = sum(
                (path, entity["id"]) in selected_pairs
                for entity in self.entities[path]
            )
            if not selected_count and path not in empty_files:
                skipped_files.append({"path": path, "count": 1})
            omitted_count = len(self.entities[path]) - selected_count
            if omitted_count:
                skipped_entities.append({"path": path, "count": omitted_count})
        return self._assemble_omitted(
            skipped_files, skipped_entities,
            len(self.all_edges) - kept_edge_count, omission_budget,
        )

    def _markdown_files(self, selected_pairs, empty_files):
        markdown_files = []
        for path in self.ranked_paths:
            selected_entities = [
                entity for entity in self.entities[path]
                if (path, entity["id"]) in selected_pairs
            ]
            if selected_entities or path in empty_files:
                markdown_files.append((self.file_ids[path], path, selected_entities))
        return markdown_files

    def _base_json_size(self, files_cost, edges_cost):
        return (
            len('{"schema_version":1,"tokens":') + len(',"files":[')
            + files_cost + len('],"edges":[') + edges_cost
            + len("]") + len("}")
        )

    def _json_size_without_tokens(self, files_cost, edges_cost, omitted):
        size = self._base_json_size(files_cost, edges_cost)
        if omitted:
            size += len(',"omitted":') + len(self.compact(omitted))
        return size

    def _fixed_point_tokens(self, size_without_tokens):
        tokens = 0
        for _ in range(16):
            estimate = tokens_for_length(size_without_tokens + len(str(tokens)) + 1)
            if estimate == tokens:
                return estimate
            tokens = estimate
        raise InvalidBudgetError(
            "repository outline JSON token estimate did not reach a fixed point"
        )

    def _estimate_selected(self, selected_pairs, omission_budget=None, empty_files=None):
        if empty_files is None:
            empty_files = self.selected_empty_files
        files_cost, selected_refs = self._files_cost_and_refs(selected_pairs, empty_files)
        kept_edge_count, edges_cost = self._kept_edge_stats(selected_refs)
        omitted = self._omitted_for(
            selected_pairs, empty_files, kept_edge_count, omission_budget
        )
        if self._uses_markdown_estimator():
            return self.render_estimator.estimate_outline(
                self._markdown_files(selected_pairs, empty_files),
                self._kept_edges_list(selected_refs), omitted,
            )
        size = self._json_size_without_tokens(files_cost, edges_cost, omitted)
        return self._fixed_point_tokens(size)

    def _selected_by_path(self, selected_pairs):
        selected_by_path = {}
        for path in self.ranked_paths:
            for entity in self.entities[path]:
                if (path, entity["id"]) in selected_pairs:
                    selected_by_path.setdefault(path, []).append(entity)
        return selected_by_path

    def _listed_refs(self, selected_by_path):
        return {
            f"{self.file_ids[path]}:{item['id']}"
            for path, items in selected_by_path.items() for item in items
        }

    def _skipped_lists(self, selected_by_path, empty_files):
        skipped_files = []
        skipped_entities = []
        for path in self.ranked_paths:
            selected_in_file = {
                entity["id"] for entity in selected_by_path.get(path, [])
            }
            if not selected_in_file and path not in empty_files:
                skipped_files.append({"path": path, "count": 1})
            omitted_entity_count = sum(
                entity["id"] not in selected_in_file
                for entity in self.entities[path]
            )
            if omitted_entity_count:
                skipped_entities.append({"path": path, "count": omitted_entity_count})
        return skipped_files, skipped_entities

    def _json_tokens_for(self, files, edges, omitted):
        files_cost = 0
        for index, file in enumerate(files):
            path = file["path"]
            items = file["entities"]
            file_cost = (
                self.file_prefix_costs[path]
                + sum(self.entity_costs[(path, item["id"])] for item in items)
                + max(0, len(items) - 1)
                + len("]}")
            )
            files_cost += file_cost + int(index > 0)
        edges_cost = sum(
            self.edge_costs[(edge["from"], edge["to"], edge["kind"])]
            for edge in edges
        )
        edges_cost += max(0, len(edges) - 1)
        json_size_without_token = self._base_json_size(files_cost, edges_cost)
        if omitted:
            json_size_without_token += (
                len(',"omitted":') + len(self.compact(omitted))
            )
        return self._fixed_point_tokens(json_size_without_token)

    def _make_payload(self, selected_pairs, omission_budget=None, empty_files=None):
        if empty_files is None:
            empty_files = self.selected_empty_files
        selected_by_path = self._selected_by_path(selected_pairs)
        listed_refs = self._listed_refs(selected_by_path)
        kept_edges = self._kept_edges_list(listed_refs)
        skipped_files, skipped_entities = self._skipped_lists(
            selected_by_path, empty_files
        )
        omitted = self._assemble_omitted(
            skipped_files, skipped_entities,
            len(self.all_edges) - len(kept_edges), omission_budget,
        )
        files_payload = [
            {
                "id": self.file_ids[path],
                "path": path,
                "entities": selected_by_path.get(path, []),
            }
            for path in self.ranked_paths
            if path in selected_by_path or path in empty_files
        ]
        payload = {
            "schema_version": 1,
            "tokens": 0,
            "files": files_payload,
            "edges": kept_edges,
        }
        if omitted:
            payload["omitted"] = omitted
        if self.render_estimator is not None:
            return _with_output_tokens(payload, self.render_estimator)
        payload["tokens"] = self._json_tokens_for(files_payload, kept_edges, omitted)
        return payload

    def _printed_tokens(self, payload):
        if self.render_estimator is None or hasattr(
            self.render_estimator, "estimate_outline"
        ):
            return payload["tokens"]
        return self.render_estimator(payload)

    def _seed_pairs(self):
        return {
            (
                self.file_by_symbol[symbol_id],
                self.ids[self.file_by_symbol[symbol_id]][symbol_id],
            )
            for symbol_id in self.seed_ids
        }

    def _select_entities(self, complete_tokens):
        self.selected_empty_files = set()
        seed_pairs = self._seed_pairs()
        seed_required_tokens = self._estimate_selected(seed_pairs, complete_tokens)
        if seed_pairs and seed_required_tokens > self.max_tokens:
            retry_tokens = min(complete_tokens, seed_required_tokens)
            raise InvalidBudgetError(
                f"required outline metadata: seed entities need more than the "
                f"{self.max_tokens}-token budget; rerun with --max-tokens "
                f"{retry_tokens}"
            )
        selected = set(seed_pairs)
        tracker = _OutlineSelectionTracker(self, selected, self.selected_empty_files)
        for path, entity in self.ordered_entities:
            if (path, entity["id"]) in selected:
                continue
            tracker.try_add(path, entity["id"], complete_tokens, self.max_tokens)
        return selected

    def _select_empty_files(self, selected, empty_paths):
        for path in empty_paths:
            candidate = set(self.selected_empty_files)
            candidate.add(path)
            if (
                self._printed_tokens(self._make_payload(selected, empty_files=candidate))
                <= self.max_tokens
            ):
                self.selected_empty_files = candidate

    def _finalize(self, selected, empty_paths, complete_tokens):
        while True:
            final = self._make_payload(selected, complete_tokens)
            if self._printed_tokens(final) <= self.max_tokens:
                break
            if self.selected_empty_files:
                removable_file = next(
                    path for path in reversed(empty_paths)
                    if path in self.selected_empty_files
                )
                self.selected_empty_files.remove(removable_file)
            elif selected:
                removable = next(
                    (path, entity["id"])
                    for path, entity in reversed(self.ordered_entities)
                    if (path, entity["id"]) in selected
                )
                selected.remove(removable)
            else:
                raise InvalidBudgetError(
                    f"required outline metadata needs {self._printed_tokens(final)} "
                    f"tokens; budget is {self.max_tokens}"
                )
        final = self._make_payload(selected, complete_tokens)
        if self._printed_tokens(final) > self.max_tokens:
            raise InvalidBudgetError(
                f"required outline metadata needs {self._printed_tokens(final)} "
                f"tokens; budget is {self.max_tokens}"
            )
        return final

    def build(self):
        empty_paths = [
            path for path in self.ranked_paths if not self.entities[path]
        ]
        complete_pairs = {
            (path, entity["id"])
            for path in self.ranked_paths for entity in self.entities[path]
        }
        complete_tokens = self._estimate_selected(
            complete_pairs, empty_files=set(empty_paths)
        )
        if complete_tokens <= self.max_tokens:
            return self._make_payload(complete_pairs, empty_files=set(empty_paths))
        selected = self._select_entities(complete_tokens)
        self._select_empty_files(selected, empty_paths)
        return self._finalize(selected, empty_paths, complete_tokens)


class _OutlineSelectionTracker:
    """Tracks incremental outline cost and omission stats as entities are admitted."""

    def __init__(self, builder, selected, empty_files):
        self.builder = builder
        self.selected = selected
        self.empty_files = empty_files
        self.selected_refs = set()
        self.selected_count = {}
        self.file_count = 0
        self.files_cost_base = 0
        self.kept_edge_count = 0
        self.edges_cost_sum = 0
        self.edges_by_source = {}
        self.edges_by_target = {}
        self.total_edges = len(builder.all_edges)
        self._build_edge_adjacency()
        self._init_skipped()
        self._apply_initial_selected()

    def _build_edge_adjacency(self):
        for edge in self.builder.all_edges:
            cost = self.builder.edge_costs[
                (edge["from"], edge["to"], edge["kind"])
            ]
            self.edges_by_source.setdefault(edge["from"], []).append(
                (edge["to"], cost)
            )
            self.edges_by_target.setdefault(edge["to"], []).append(
                (edge["from"], cost)
            )

    def _init_skipped(self):
        b = self.builder
        self.skipped_files_n = 0
        self.skipped_files_len_sum = 0
        self.skipped_entities_n = 0
        self.skipped_entities_len_sum = 0
        for path in b.ranked_paths:
            if path in self.empty_files:
                self.file_count += 1
                self.files_cost_base += b.file_prefix_costs[path] + len("]}")
            else:
                self.skipped_files_n += 1
                self.skipped_files_len_sum += b.file_entry_lens[path]
            total = b.entity_count_by_path[path]
            if total:
                self.skipped_entities_n += 1
                self.skipped_entities_len_sum += self._entity_entry_len(path, total)

    def _apply_initial_selected(self):
        b = self.builder
        for path, entity_id in list(self.selected):
            if path in b.ranked_path_set and (path, entity_id) in b.entity_costs:
                self._apply(path, entity_id)

    def _entity_entry_len(self, path, count):
        return (
            self.builder.entity_entry_prefix_lens[path] + len(str(count)) + len("}")
        )

    def _apply(self, path, entity_id):
        b = self.builder
        c0 = self.selected_count.get(path, 0)
        cost = b.entity_costs[(path, entity_id)]
        self._update_omitted_on_add(path, c0)
        self._update_files_on_add(path, c0, cost)
        self.selected_count[path] = c0 + 1
        self._add_incident_edges(f"{b.file_ids[path]}:{entity_id}")

    def _update_omitted_on_add(self, path, c0):
        b = self.builder
        if c0 == 0 and path not in self.empty_files:
            self.skipped_files_n -= 1
            self.skipped_files_len_sum -= b.file_entry_lens[path]
        total = b.entity_count_by_path[path]
        old_omitted = total - c0
        self.skipped_entities_len_sum -= self._entity_entry_len(path, old_omitted)
        new_omitted = old_omitted - 1
        if new_omitted > 0:
            self.skipped_entities_len_sum += self._entity_entry_len(path, new_omitted)
        else:
            self.skipped_entities_n -= 1

    def _update_files_on_add(self, path, c0, cost):
        if c0 == 0:
            self.file_count += 1
            self.files_cost_base += (
                self.builder.file_prefix_costs[path] + cost + len("]}")
            )
        else:
            self.files_cost_base += cost + 1

    def _add_incident_edges(self, ref):
        self.selected_refs.add(ref)
        for to_ref, cost in self.edges_by_source.get(ref, ()):
            if to_ref in self.selected_refs:
                self.kept_edge_count += 1
                self.edges_cost_sum += cost
        for from_ref, cost in self.edges_by_target.get(ref, ()):
            if from_ref != ref and from_ref in self.selected_refs:
                self.kept_edge_count += 1
                self.edges_cost_sum += cost

    def _snapshot(self, path):
        return (
            self.selected_count.get(path, 0),
            self.file_count, self.files_cost_base,
            self.kept_edge_count, self.edges_cost_sum,
            self.skipped_files_n, self.skipped_files_len_sum,
            self.skipped_entities_n, self.skipped_entities_len_sum,
        )

    def _rollback(self, path, entity_id, snapshot):
        (
            c0, self.file_count, self.files_cost_base,
            self.kept_edge_count, self.edges_cost_sum,
            self.skipped_files_n, self.skipped_files_len_sum,
            self.skipped_entities_n, self.skipped_entities_len_sum,
        ) = snapshot
        self.selected.discard((path, entity_id))
        self.selected_refs.discard(
            f"{self.builder.file_ids[path]}:{entity_id}"
        )
        if c0:
            self.selected_count[path] = c0
        else:
            self.selected_count.pop(path, None)

    def try_add(self, path, entity_id, omission_budget, max_tokens):
        snapshot = self._snapshot(path)
        self.selected.add((path, entity_id))
        self._apply(path, entity_id)
        if self.estimate(omission_budget) <= max_tokens:
            return True
        self._rollback(path, entity_id, snapshot)
        return False

    def _has_omitted(self):
        return bool(
            self.skipped_files_n or self.skipped_entities_n
            or self.total_edges - self.kept_edge_count
        )

    def _omitted_compact_len(self, omission_budget):
        omitted_edges = self.total_edges - self.kept_edge_count
        parts = []
        if self.skipped_files_n:
            parts.append(
                len('"files":') + len("[") + self.skipped_files_len_sum
                + (self.skipped_files_n - 1) + len("]")
            )
        if self.skipped_entities_n:
            parts.append(
                len('"entities":') + len("[") + self.skipped_entities_len_sum
                + (self.skipped_entities_n - 1) + len("]")
            )
        if omitted_edges:
            parts.append(len('"edges":') + len(str(omitted_edges)))
        if parts and omission_budget is not None:
            parts.append(len('"max_tokens":') + len(str(omission_budget)))
        if not parts:
            return len("{}")
        return len("{") + sum(parts) + (len(parts) - 1) + len("}")

    def _markdown_files(self):
        b = self.builder
        markdown_files = []
        for path in b.ranked_paths:
            selected_entities = [
                entity for entity in b.entities[path]
                if (path, entity["id"]) in self.selected
            ]
            if selected_entities or path in self.empty_files:
                markdown_files.append(
                    (b.file_ids[path], path, selected_entities)
                )
        return markdown_files

    def _omitted_dict(self, omission_budget):
        b = self.builder
        skipped_files = []
        skipped_entities = []
        for path in b.ranked_paths:
            count = self.selected_count.get(path, 0)
            if not count and path not in self.empty_files:
                skipped_files.append({"path": path, "count": 1})
            omitted_count = b.entity_count_by_path[path] - count
            if omitted_count:
                skipped_entities.append({"path": path, "count": omitted_count})
        return b._assemble_omitted(
            skipped_files, skipped_entities,
            self.total_edges - self.kept_edge_count, omission_budget,
        )

    def estimate(self, omission_budget):
        if self.builder._uses_markdown_estimator():
            return self.builder.render_estimator.estimate_outline(
                self._markdown_files(),
                self.builder._kept_edges_list(self.selected_refs),
                self._omitted_dict(omission_budget),
            )
        files_cost = self.files_cost_base + max(0, self.file_count - 1)
        edges_cost = self.edges_cost_sum + max(0, self.kept_edge_count - 1)
        size = self.builder._base_json_size(files_cost, edges_cost)
        if self._has_omitted():
            size += len(',"omitted":') + self._omitted_compact_len(omission_budget)
        return self.builder._fixed_point_tokens(size)
