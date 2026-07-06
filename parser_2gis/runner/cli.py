from __future__ import annotations

from ..exceptions import ChromeRuntimeException, ChromeUserAbortException
from ..logger import logger
from ..parser import get_parser
from ..writer import get_writer, GoogleSheetsWriter
from .runner import AbstractRunner


class CLIRunner(AbstractRunner):
    """CLI runner.

    Args:
        urls: 2GIS URLs with items to be collected.
        output_path: Path to the result file.
        format: `csv`, `xlsx` or `json` format.
        config: Configuration.
    """
    def start(self):
        logger.info('Парсинг запущен.')

        gsheets_writer = None
        try:
            with get_writer(self._output_path, self._format, self._config.writer) as writer:
                # Also write to Google Sheets if configured
                if self._config.gsheets_id:
                    try:
                        gsheets_writer = GoogleSheetsWriter(
                            self._config.gsheets_id,
                            self._config.writer,
                            self._config.gsheets_credentials,
                        )
                        gsheets_writer.__enter__()
                        logger.info('Google Sheets запись включена (таблица: %s)', self._config.gsheets_id)
                    except Exception as e:
                        logger.error('Ошибка инициализации Google Sheets: %s', e)

                # Wrap writers into a single writer interface
                class _MultiWriter:
                    """Writes to multiple writers simultaneously."""
                    def __init__(self, writers):
                        self._writers = writers
                    def write(self, doc):
                        for w in self._writers:
                            w.write(doc)

                writers = [writer]
                if gsheets_writer:
                    writers.append(gsheets_writer)
                multi_writer = _MultiWriter(writers)

                for url in self._urls:
                    logger.info(f'Парсинг ссылки {url}')
                    with get_parser(url,
                                    chrome_options=self._config.chrome,
                                    parser_options=self._config.parser) as parser:
                        try:
                            parser.parse(multi_writer)
                        finally:
                            logger.info('Парсинг ссылки завершён.')
        except (KeyboardInterrupt, ChromeUserAbortException):
            logger.error('Работа парсера прервана пользователем.')
        except Exception as e:
            if isinstance(e, ChromeRuntimeException) and str(e) == 'Tab has been stopped':
                logger.error('Вкладка браузера была закрыта.')
            else:
                logger.error('Ошибка во время работы парсера.', exc_info=True)
        finally:
            if gsheets_writer:
                try:
                    gsheets_writer.__exit__(None, None, None)
                except Exception:
                    pass
            logger.info('Парсинг завершён.')

    def stop(self):
        pass