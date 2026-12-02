import sys

if sys.version_info < (3, 12):
    raise ImportError(f"codegraph-slicer requires Python 3.12+, found {sys.version.split()[0]}")

from .ast_extractor import CodeGraphError as CodeGraphError
from .ast_extractor import CodeGraphParseError as CodeGraphParseError
from .ast_extractor import Edge as Edge
from .ast_extractor import FileAnalysis as FileAnalysis
from .ast_extractor import Symbol as Symbol
from .ast_extractor import extract_file as extract_file
from .delta import compute_delta as compute_delta
from .flow import FlowBudgetExceeded as FlowBudgetExceeded
from .flow import FlowQueryError as FlowQueryError
from .flow import UnsupportedFlowError as UnsupportedFlowError
from .flow import analyze_flow as analyze_flow
from .flow import slice_flow as slice_flow
from .flow_query import query_flow as query_flow
from .output_compactor import canonicalize_kv_prefix_text as canonicalize_kv_prefix_text
from .output_compactor import compact_tool_output as compact_tool_output
from .output_compactor import restore_tool_output as restore_tool_output
from .pagerank import UnknownSeedError as UnknownSeedError
from .pagerank import build_repo_map as build_repo_map
from .pagerank import rank as rank
from .slicer import AnchorNotFoundError as AnchorNotFoundError
from .slicer import InvalidBudgetError as InvalidBudgetError
from .slicer import RequiredAnchorOverflow as RequiredAnchorOverflow
from .slicer import slice_context as slice_context
from .router import inspect_scale_structure as inspect_scale_structure
from .router import route_prompt as route_prompt
from .store import GraphStore as GraphStore
from .store import InvalidRevisionError as InvalidRevisionError

__version__ = "0.3.15"
