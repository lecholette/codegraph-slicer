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
from .taint import FunctionSummary as FunctionSummary
from .taint import TaintProvider as TaintProvider
from .taint import TaintReport as TaintReport
from .taint import query_taint as query_taint
from .taint import register_taint_provider as register_taint_provider
from .taint import render_taint_markdown as render_taint_markdown
from .taint_specs import DEFAULT_PYTHON_SPEC as DEFAULT_PYTHON_SPEC
from .taint_specs import TaintSpecError as TaintSpecError
from .taint_specs import load_spec as load_spec
from .store import InvalidRevisionError as InvalidRevisionError

__version__ = "0.3.20"
