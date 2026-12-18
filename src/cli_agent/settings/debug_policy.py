"""Resolve content diagnostics against the machine/host administrative grant."""
from dataclasses import replace
import logging

from cli_agent.settings.config import AppConfig, LoggingConfig

logger = logging.getLogger(__name__)


def effective_trace_logging(config: LoggingConfig, policy: object, *, requested: bool = False) -> LoggingConfig:
    configured = getattr(config, "debug_trace", False)
    trace = requested is True or configured is True
    if trace and getattr(policy, "allow_debug_trace", False) is not True:
        logger.warning("Debug trace requested but disabled by administrative policy (logging.allow_debug_trace).")
        trace = False
    return config if trace == configured else replace(config, debug_trace=trace)


def effective_debug_config(config: AppConfig, policy: object, *, requested: bool = False) -> AppConfig:
    logging_config = effective_trace_logging(config.logging, policy, requested=requested)
    dump = config.dump_llm_context is True
    if dump and getattr(policy, "allow_debug_trace", False) is not True:
        logger.warning("Context dumps requested but disabled by administrative policy (logging.allow_debug_trace).")
        dump = False
    if logging_config is config.logging and dump == config.dump_llm_context:
        return config
    return replace(config, logging=logging_config, dump_llm_context=dump)
