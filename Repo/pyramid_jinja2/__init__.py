import inspect
import os
import posixpath
import sys
import threading

from jinja2 import Environment as _Jinja2Environment

from jinja2.exceptions import TemplateNotFound
from jinja2.loaders import FileSystemLoader
from jinja2.utils import open_if_exists

from pyramid.asset import abspath_from_asset_spec
from pyramid.path import DottedNameResolver

from zope.deprecation import deprecated
from zope.interface import Interface

from .compat import text_type
from .settings import (
    parse_env_options_from_settings,
    parse_loader_options_from_settings,
    parse_multiline,
)


ENV_CONFIG_PHASE = 0
EXTRAS_CONFIG_PHASE = 1


class IJinja2Environment(Interface):
    pass


class Environment(_Jinja2Environment):
    def join_path(self, uri, parent):
        if os.path.isabs(uri) or ':' in uri:
            # we have an asset spec or absolute path
            return uri

        # make template lookup parent-relative
        if not os.path.isabs(parent) and ':' in parent:
            # parent is an asset spec
            ppkg, ppath = parent.split(':', 1)
            reluri = posixpath.join(posixpath.dirname(ppath), uri)
            return '{0}:{1}'.format(ppkg, reluri)

        # parent is just a normal path
        return posixpath.join(posixpath.dirname(parent), uri)


class FileInfo(object):
    open_if_exists = staticmethod(open_if_exists)
    getmtime = staticmethod(os.path.getmtime)

    def __init__(self, filename, encoding='utf-8'):
        self.filename = filename
        self.encoding = encoding

    def _delay_init(self):
        f = self.open_if_exists(self.filename)
        if f is None:
            from jinja2 import TemplateNotFound
            raise TemplateNotFound(self.filename)
        self._mtime = self.getmtime(self.filename)

        data = ''
        try:
            data = f.read()
        finally:
            f.close()

        if not isinstance(data, text_type):
            data = data.decode(self.encoding)
        self._contents = data

    @property
    def contents(self):
        if not hasattr(self, '_contents'):
            self._delay_init()
        return self._contents

    @property
    def mtime(self):
        if not hasattr(self, '_mtime'):
            self._delay_init()
        return self._mtime

    def uptodate(self):
        try:
            return self.getmtime(self.filename) == self.mtime
        except OSError:
            return False


class _PackageFinder(object):
    inspect = staticmethod(inspect)

    def caller_package(self, excludes=()):
        """A list of excluded patterns, optionally containing a `.` suffix.
        For example, ``'pyramid.'`` would exclude exclude ``'pyramid.config'``
        but not ``'pyramid'``.
        """
        for frame_info in self.inspect.stack()[1:]:
            module_name = frame_info[0].f_globals.get('__name__')
            if module_name is None:
                continue
            for exclude in excludes:
                if exclude.endswith('.'):
                    if module_name.startswith(exclude):
                        break
                else:
                    if module_name == exclude:
                        break
            else:
                try:
                    return sys.modules[module_name].__package__
                except (KeyError, AttributeError):
                    # Some modules don't have __package__ set
                    if '.' in module_name:
                        parent_name = '.'.join(module_name.split('.')[:-1])
                        try:
                            return sys.modules[parent_name]
                        except KeyError:
                            continue
                    continue
        return None


_caller_package = _PackageFinder().caller_package


class SmartAssetSpecLoader(FileSystemLoader):
    '''A Jinja2 template loader that knows how to handle
    asset specifications.
    '''

    def __init__(self, searchpath=(), encoding='utf-8', debug=False):
        FileSystemLoader.__init__(self, searchpath, encoding)
        self.debug = debug

    def list_templates(self):
        raise TypeError('Cannot list templates')

    def get_source(self, environment, template):
        # Handle legacy asset: prefix
        if template.startswith('asset:'):
            template = template[6:]

        # If template contains colon, treat as asset specification
        if ':' in template:
            try:
                filename = abspath_from_asset_spec(template)
                fi = FileInfo(filename, self.encoding)
                return fi.contents, fi.filename, fi.uptodate
            except (ImportError, AttributeError):
                raise TemplateNotFound(template)

        # Otherwise, try to load from search path using parent class
        return FileSystemLoader.get_source(self, environment, template)


class Jinja2TemplateRenderer(object):
    '''Renderer for a jinja2 template'''
    def __init__(self, template_loader):
        self.template_loader = template_loader

    def __call__(self, value, system):
        try:
            template = self.template_loader()
        except TemplateNotFound as ex:
            raise ex
        except (TypeError, ValueError) as ex:
            raise ex
        if not isinstance(value, dict):
            raise ValueError('renderer received non-dict value')
        return template.render(value)


class Jinja2RendererFactory(object):
    environment = None

    def __call__(self, info):
        name, package = info.name, info.package

        def template_loader():
            # first try a caller-relative template if possible
            try:
                if ':' not in name and package is not None:
                    name_with_package = '%s:%s' % (package.__name__, name)
                    return self.environment.get_template(name_with_package)
            except TemplateNotFound:
                pass

            # fallback to search path
            return self.environment.get_template(name)

        return Jinja2TemplateRenderer(template_loader)


_factory_lock = threading.Lock()


def renderer_factory(info):
    _factory_lock.acquire()
    try:
        registry = info.registry
        env = registry.queryUtility(IJinja2Environment)
        if env is None:
            resolver = DottedNameResolver(package=info.package)
            loader_opts = parse_loader_options_from_settings(
                registry.settings, 'jinja2.', resolver.maybe_resolve, info.package)
            env_opts = parse_env_options_from_settings(
                registry.settings, 'jinja2.', resolver.maybe_resolve, info.package)

            directories = loader_opts.pop('searchpath', ())
            if not directories:
                # If no directories configured, try to find caller package
                caller_pkg = _caller_package()
                if caller_pkg:
                    resolved_pkg = resolver.maybe_resolve(caller_pkg)
                    if resolved_pkg:
                        directories = [resolved_pkg]

            # Convert all directories to strings
            string_directories = []
            for d in directories:
                if hasattr(d, '__fspath__'):
                    string_directories.append(d.__fspath__())
                else:
                    string_directories.append(str(d))

            loader = SmartAssetSpecLoader(
                searchpath=string_directories,
                encoding=loader_opts.get('encoding', 'utf-8'),
                debug=loader_opts.get('debug', False)
            )

            # Extract non-Environment options
            gettext = env_opts.pop('gettext', None)
            filters = env_opts.pop('filters', {})
            tests = env_opts.pop('tests', {})
            globals = env_opts.pop('globals', {})
            newstyle = env_opts.pop('newstyle', True)

            env = Environment(loader=loader, **env_opts)

            # Add filters, tests, globals
            env.filters.update(filters)
            env.tests.update(tests)
            env.globals.update(globals)

            # Set up gettext if available
            if gettext:
                env.install_gettext_callables(
                    gettext.gettext, gettext.ngettext, newstyle=newstyle)

            registry.registerUtility(env, IJinja2Environment)
    finally:
        _factory_lock.release()

    factory = Jinja2RendererFactory()
    factory.environment = env
    return factory(info)


deprecated(
    'renderer_factory',
    'The pyramid_jinja2.renderer_factory was deprecated in version 2.0 and '
    'will be removed in the future. You should upgrade to the newer '
    'config.add_jinja2_renderer() API.')


def add_jinja2_search_path(config, searchpath, name='.jinja2'):
    """
    This function is added as a method of a :term:`Configurator`, and
    should not be called directly.  Instead it should be called like so after
    ``pyramid_jinja2`` has been passed to ``config.include``:

    .. code-block:: python

       config.add_jinja2_search_path('anotherpackage:templates/')

    It will add the directory or :term:`asset spec` passed as ``searchpath``
    to the current search path of the :class:`jinja2.Environment` used
    by the renderer identified by ``name``.

    """
    def register():
        env = config.registry.queryUtility(IJinja2Environment, name=name)
        if env is not None and env.loader is not None:
            if ':' in searchpath:
                # This is an asset specification
                abspath = abspath_from_asset_spec(searchpath)
            else:
                # This is a regular path, resolve it
                resolver = DottedNameResolver(package=config.package)
                abspath = resolver.maybe_resolve(searchpath)

            if hasattr(abspath, '__fspath__'):
                abspath = abspath.__fspath__()
            else:
                abspath = str(abspath)
            if abspath not in env.loader.searchpath:
                env.loader.searchpath.append(abspath)
    config.action(None, register, order=EXTRAS_CONFIG_PHASE)


def add_jinja2_extension(config, ext, name='.jinja2'):
    """
    This function is added as a method of a :term:`Configurator`, and
    should not be called directly.  Instead it should be called like so after
    ``pyramid_jinja2`` has been passed to ``config.include``:

    .. code-block:: python

       config.add_jinja2_extension(myext)

    It will add the Jinja2 extension passed as ``ext`` to the current
    :class:`jinja2.Environment` used by the renderer named ``name``.

    """
    def register():
        env = config.registry.queryUtility(IJinja2Environment, name=name)
        if env is not None:
            resolver = DottedNameResolver(package=config.package)
            extension = resolver.maybe_resolve(ext)
            env.add_extension(extension)
    config.action(None, register, order=EXTRAS_CONFIG_PHASE)


def get_jinja2_environment(config, name='.jinja2'):
    """
    This function is added as a method of a :term:`Configurator`, and
    should not be called directly.  Instead it should be called like so after
    ``pyramid_jinja2`` has been passed to ``config.include``:

    .. code-block:: python

       config.get_jinja2_environment()

    It will return the configured ``jinja2.Environment`` for the
    renderer named ``name``. Configuration is delayed until a call to
    ``config.commit()`` or ``config.make_wsgi_app()``. As such, if this
    method is called prior to committing the changes, it may return ``None``.

    """
    return config.registry.queryUtility(IJinja2Environment, name=name)


def create_environment_from_options(env_opts, loader_opts):
    searchpath = loader_opts.get('searchpath', [])

    # Convert all searchpath items to strings
    string_searchpath = []
    for d in searchpath:
        if hasattr(d, '__fspath__'):
            string_searchpath.append(d.__fspath__())
        else:
            string_searchpath.append(str(d))

    loader = SmartAssetSpecLoader(
        searchpath=string_searchpath,
        encoding=loader_opts.get('encoding', 'utf-8')
    )

    # Extract non-Environment options
    gettext = env_opts.pop('gettext', None)
    filters = env_opts.pop('filters', {})
    tests = env_opts.pop('tests', {})
    globals = env_opts.pop('globals', {})
    newstyle = env_opts.pop('newstyle', True)

    env = Environment(
        loader=loader,
        **env_opts
    )

    # Add any filters, tests, globals
    env.filters.update(filters)
    env.tests.update(tests)
    env.globals.update(globals)

    # Set up gettext if available
    if gettext:
        env.install_gettext_callables(
            gettext.gettext, gettext.ngettext, newstyle=newstyle)

    return env


def add_jinja2_renderer(config, name, settings_prefix='jinja2.', package=None):
    """
    This function is added as a method of a :term:`Configurator`, and
    should not be called directly.  Instead it should be called like so after
    ``pyramid_jinja2`` has been passed to ``config.include``:

    .. code-block:: python

       config.add_jinja2_renderer('.html', settings_prefix='jinja2.')

    It will register a new renderer, loaded from settings at the specified
    ``settings_prefix`` prefix. This renderer will be active for files using
    the specified extension ``name``.

    """
    renderer_factory = Jinja2RendererFactory()
    config.add_renderer(name, renderer_factory)

    package = package or config.package
    resolver = DottedNameResolver(package=package)

    def register():
        registry = config.registry
        settings = config.get_settings()

        loader_opts = parse_loader_options_from_settings(
            settings,
            settings_prefix,
            resolver.maybe_resolve,
            package,
        )
        env_opts = parse_env_options_from_settings(
            settings,
            settings_prefix,
            resolver.maybe_resolve,
            package,
        )
        env = create_environment_from_options(env_opts, loader_opts)
        renderer_factory.environment = env

        registry.registerUtility(env, IJinja2Environment, name=name)

    config.action(
        ('jinja2-renderer', name), register, order=ENV_CONFIG_PHASE)


def includeme(config):
    """Set up standard configurator registrations.  Use via:

    .. code-block:: python

       config = Configurator()
       config.include('pyramid_jinja2')

    Once this function has been invoked, the ``.jinja2`` renderer is
    available for use in Pyramid and these new directives are available as
    methods of the configurator:

    - ``add_jinja2_renderer``: Add a new Jinja2 renderer, with a different
      file extension and/or settings.

    - ``add_jinja2_search_path``: Add a new location to the search path
      for the specified renderer.

    - ``add_jinja2_extension``: Add a list of extensions to the Jinja2
      environment used by the specified renderer.

    - ``get_jinja2_environment``: Return the :class:`jinja2.Environment`
      used by the specified renderer.

    """
    config.add_directive('add_jinja2_renderer', add_jinja2_renderer)
    config.add_directive('add_jinja2_search_path', add_jinja2_search_path)
    config.add_directive('add_jinja2_extension', add_jinja2_extension)
    config.add_directive('get_jinja2_environment', get_jinja2_environment)

    config.add_jinja2_renderer('.jinja2')
