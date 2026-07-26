import logging
import os
from datetime import datetime

def setup_logging(log_level=logging.INFO, module_name=None, config=None):
    """
    Setup logging for the application with module-specific log files.
    
    Args:
        log_level: Logging level (default: INFO)
        module_name: Name of the module for specific log file (optional)
        config: Logging configuration dictionary (optional)
    """
    # Use config if provided, otherwise use defaults
    if config:
        log_level = getattr(logging, config.get('level', 'INFO').upper())
        log_format = config.get('format', '%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        log_file_name = config.get('file', 'trading_bot.log')
    else:
        log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        log_file_name = 'trading_bot.log'
    
    # Create logs directory if it doesn't exist
    log_dir = 'logs'
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)
    
    # Create daily log file
    today = datetime.now().strftime('%Y-%m-%d')
    if module_name:
        log_file = os.path.join(log_dir, f'{module_name}_{today}.log')
    else:
        log_file = os.path.join(log_dir, f'trading_{today}.log')
    
    # Create formatter
    formatter = logging.Formatter(log_format)
    
    # Create file handler
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(formatter)
    
    # Create console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    
    # Get root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)
    
    # Clear existing handlers to avoid duplicates
    root_logger.handlers.clear()
    
    # Add handlers
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    
    # Set specific log levels for external libraries
    logging.getLogger('requests').setLevel(logging.WARNING)
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    
    return log_file

def get_logger(module_name):
    """
    Get a logger for a specific module.
    
    Args:
        module_name: Name of the module
        
    Returns:
        Logger instance configured for the module
    """
    return logging.getLogger(module_name) 