"""
NeuroCode Parser Package.

Tree-sitter based Python code parser for the visualization system.
Requires Python 3.11+.
"""

from parser.ast_analyzer import ASTAnalyzer
from parser.models import (
    AccessType,
    ClassInfo,
    DecoratorInfo,
    FunctionInfo,
    ImportInfo,
    ModuleInfo,
    NodeType,
    ParameterInfo,
    Relationship,
    RelationshipType,
    SourceLocation,
    VariableInfo,
)
from parser.relationship_extractor import RelationshipExtractor
from parser.tree_sitter_parser import TreeSitterParser

__all__ = [
    # Enums
    "NodeType",
    "RelationshipType",
    "AccessType",
    # Data classes
    "SourceLocation",
    "VariableInfo",
    "ParameterInfo",
    "DecoratorInfo",
    "ImportInfo",
    "FunctionInfo",
    "ClassInfo",
    "ModuleInfo",
    "Relationship",
    # Parser classes
    "TreeSitterParser",
    "ASTAnalyzer",
    "RelationshipExtractor",
]
