import io
from os import makedirs, unlink, listdir, path
from pathlib import Path
from shutil import copyfileobj
from re import sub
from tempfile import NamedTemporaryFile
from contextlib import contextmanager
from typing import Optional, Union, Callable

from PIL import Image
from deprecated.sphinx import deprecated
import requests

from ocrd_models import OcrdMets, OcrdFile
from ocrd_models.ocrd_file import ClientSideOcrdFile
from ocrd_models.ocrd_page import parse, to_xml
from ocrd_modelfactory import exif_from_filename, page_from_file
from ocrd_utils import (
    atomic_write,
    config,
    getLogger,
    image_from_filename,
    image_from_page,
    image_from_segment,
    bbox_from_polygon,
    pushd_popd,
    deprecated_alias,
    DEFAULT_METS_BASENAME,
    MIME_TO_EXT,
    MIME_TO_PIL,
    MIMETYPE_PAGE,
    REGEX_PREFIX,
)

from .workspace_backup import WorkspaceBackupManager
from .mets_server import ClientSideOcrdMets

__all__ = ['Workspace']


@contextmanager
def download_temporary_file(url):
    with NamedTemporaryFile(prefix='ocrd-download-') as f:
        with requests.get(url) as r:
            f.write(r.content)
        yield f


class Workspace():
    """
    A workspace is a temporary directory set up for a processor. It's the
    interface to the METS/PAGE XML and delegates download and upload to the
    :py:class:`ocrd.resolver.Resolver`.

    Args:
        resolver (:py:class:`ocrd.Resolver`) : `Resolver` instance
        directory (string) : Filesystem path to work in
        mets (:py:class:`ocrd_models.ocrd_mets.OcrdMets`) : `OcrdMets` representing this workspace.
            If `None`, then loaded from ``directory``/``mets_basename``
            or delegated to ``mets_server_url``.
        mets_basename (string, mets.xml) : Basename of the METS XML file in the workspace directory.
        mets_server_url (string, None) : URI of TCP or local path of UDS for METS server handling the
            `OcrdMets` of this workspace. If `None`, then the METS will be read from and written to
            the filesystem directly.
        baseurl (string, None) : Base URL to prefix to relative URL.
    """

    def __init__(
        self,
        resolver,
        directory,
        mets: Optional[Union[OcrdMets, ClientSideOcrdMets]] = None,
        mets_basename=DEFAULT_METS_BASENAME,
        automatic_backup=False,
        baseurl=None,
        mets_server_url=None
    ):
        self.resolver = resolver
        self.directory = directory
        self.mets_target = str(Path(directory, mets_basename))
        self.is_remote = bool(mets_server_url)
        if mets is None:
            if self.is_remote:
                mets = ClientSideOcrdMets(mets_server_url, self.directory)
                if mets.workspace_path != self.directory:
                    raise ValueError(
                        f"METS server {mets_server_url} workspace directory '{mets.workspace_path}' differs "
                        f"from local workspace directory '{self.directory}'. These are not the same workspaces.")
            else:
                mets = OcrdMets(filename=self.mets_target)
        self.mets = mets
        if automatic_backup:
            self.automatic_backup = WorkspaceBackupManager(self)
            self.automatic_backup.add()
        else:
            self.automatic_backup = None
        self.baseurl = baseurl
        #  print(mets.to_xml(xmllint=True).decode('utf-8'))

    def __repr__(self):
        return 'Workspace[remote=%s, directory=%s, baseurl=%s, file_groups=%s, files=%s]' % (
            self.is_remote,
            self.directory,
            self.baseurl,
            self.mets.file_groups,
            [str(f) for f in self.mets.find_all_files()],
        )

    def reload_mets(self):
        """
        Reload METS from the filesystem.
        """
        if self.is_remote:
            self.mets.reload()
        else:
            self.mets = OcrdMets(filename=self.mets_target)

    @deprecated_alias(pageId="page_id")
    @deprecated_alias(ID="file_id")
    @deprecated_alias(fileGrp="file_grp")
    @deprecated_alias(fileGrp_mapping="filegrp_mapping")
    def merge(self, other_workspace, copy_files=True, overwrite=False, **kwargs):
        """
        Merge ``other_workspace`` into this one

        See :py:meth:`ocrd_models.ocrd_mets.OcrdMets.merge` for the `kwargs`

        Keyword Args:
            copy_files (boolean): Whether to copy files from `other_workspace` to this one
        """
        def after_add_cb(f):
            """callback to run on merged OcrdFile instances in the destination"""
            if not f.local_filename:
                # OcrdFile has no local_filename, so nothing to be copied
                return
            if not copy_files:
                fpath_src = Path(other_workspace.directory).resolve()
                fpath_dst = Path(self.directory).resolve()
                dstprefix = fpath_src.relative_to(fpath_dst)  # raises ValueError if not a subpath
                f.local_filename = dstprefix / f.local_filename
                return
            fpath_src = Path(other_workspace.directory, f.local_filename)
            fpath_dest = Path(self.directory, f.local_filename)
            if fpath_src.exists():
                if fpath_dest.exists() and not overwrite:
                    raise FileExistsError("Copying %s to %s would overwrite the latter" % (fpath_src, fpath_dest))
                if not fpath_dest.parent.is_dir():
                    makedirs(str(fpath_dest.parent))
                with open(str(fpath_src), 'rb') as fstream_in, open(str(fpath_dest), 'wb') as fstream_out:
                    copyfileobj(fstream_in, fstream_out)
        if 'page_id' in kwargs:
            kwargs['pageId'] = kwargs.pop('page_id')
        if 'file_id' in kwargs:
            kwargs['ID'] = kwargs.pop('file_id')
        if 'file_grp' in kwargs:
            kwargs['fileGrp'] = kwargs.pop('file_grp')
        if 'filegrp_mapping' in kwargs:
            kwargs['fileGrp_mapping'] = kwargs.pop('filegrp_mapping')

        self.mets.merge(other_workspace.mets, after_add_cb=after_add_cb, **kwargs)

    @deprecated(version='1.0.0', reason="Use workspace.download_file")
    def download_url(self, url, **kwargs):
        """
        Download a URL to the workspace.

        Args:
            url (string): URL to download to directory
            **kwargs : See :py:class:`ocrd_models.ocrd_file.OcrdFile`

        Returns:
            The local filename of the downloaded file
        """
        dummy_mets = OcrdMets.empty_mets()
        f = dummy_mets.add_file('DEPRECATED', ID=Path(url).name, url=url)
        f = self.download_file(f)
        return f.local_filename

    def download_file(self, f, _recursion_count=0):
        """
        Download a :py:class:`ocrd_models.ocrd_file.OcrdFile` to the workspace.
        """
        log = getLogger('ocrd.workspace.download_file')
        with pushd_popd(self.directory):
            if f.local_filename:
                file_path = Path(f.local_filename).absolute()
                if file_path.exists():
                    try:
                        file_path.relative_to(Path(self.directory).resolve())  # raises ValueError if not relative
                        # If the f.local_filename exists and is within self.directory, nothing to do
                        log.debug(f"'local_filename' {f.local_filename} already within {self.directory} - nothing to do")
                    except ValueError:
                        # f.local_filename exists, but not within self.directory, copy it
                        log.debug("Copying 'local_filename' %s to workspace directory %s" % (
                            f.local_filename, self.directory))
                        f.local_filename = self.resolver.download_to_directory(self.directory, f.local_filename,
                                                                               subdir=f.fileGrp)
                    return f
                if f.url:
                    log.debug("OcrdFile has 'local_filename' but it doesn't resolve - "
                              "trying to download from 'url' %s", f.url)
                    url = f.url
                elif self.baseurl:
                    log.debug("OcrdFile has 'local_filename' but it doesn't resolve, and no 'url' - "
                              "trying 'baseurl' %s with 'local_filename' %s",
                              self.baseurl, f.local_filename)
                    url = '%s/%s' % (self.baseurl, f.local_filename)
                else:
                    raise FileNotFoundError(f"'local_filename' {f.local_filename} points to non-existing file, "
                                            "and no 'url' to download and no 'baseurl' set on workspace - nothing we can do.")
                file_path = Path(f.local_filename)
                self.resolver.download_to_directory(self.directory, url, subdir=file_path.parent, basename=file_path.name)
                return f
            if f.url:
                # If f.url is set, download the file to the workspace
                basename = '%s%s' % (f.ID, MIME_TO_EXT.get(f.mimetype, '')) if f.ID else f.basename
                f.local_filename = self.resolver.download_to_directory(self.directory, f.url,
                                                                       subdir=f.fileGrp, basename=basename)
                return f
            # If neither f.local_filename nor f.url is set, fail
            raise ValueError(f"OcrdFile {f} has neither 'url' nor 'local_filename', so cannot be downloaded")

    def remove_file(self, file_id, force=False, keep_file=False, page_recursive=False, page_same_group=False):
        """
        Remove a METS `file` from the workspace.

        Arguments:
            file_id (string|:py:class:`ocrd_models.ocrd_file.OcrdFile`): `@ID` of the METS `file`
                to delete or the file itself
        Keyword Args:
            force (boolean): Continue removing even if file not found in METS
            keep_file (boolean): Whether to keep files on disk
            page_recursive (boolean): Whether to remove all images referenced in the file
                if the file is a PAGE-XML document.
            page_same_group (boolean): Remove only images in the same file group as the PAGE-XML.
                Has no effect unless ``page_recursive`` is `True`.
        """
        log = getLogger('ocrd.workspace.remove_file')
        log.debug('Deleting mets:file %s', file_id)
        if isinstance(file_id, OcrdFile):
            file_id = file_id.ID
        try:
            try:
                ocrd_file = next(self.mets.find_files(ID=file_id))
            except StopIteration:
                if file_id.startswith(REGEX_PREFIX):
                    # allow empty results if filter criteria involve a regex
                    return None
                raise FileNotFoundError("File %s not found in METS" % file_id)
            if page_recursive and ocrd_file.mimetype == MIMETYPE_PAGE:
                with pushd_popd(self.directory):
                    ocrd_page = parse(self.download_file(ocrd_file).local_filename, silence=True)
                    for img_url in ocrd_page.get_AllAlternativeImagePaths():
                        img_kwargs = {'local_filename': img_url}
                        if page_same_group:
                            img_kwargs['fileGrp'] = ocrd_file.fileGrp
                        for img_file in self.mets.find_files(**img_kwargs):
                            self.remove_file(img_file, keep_file=keep_file, force=force)
            if not keep_file:
                with pushd_popd(self.directory):
                    if not ocrd_file.local_filename:
                        if force:
                            log.debug("File not locally available but --force is set: %s", ocrd_file)
                        else:
                            raise Exception("File not locally available %s" % ocrd_file)
                    else:
                        log.debug("rm %s [cwd=%s]", ocrd_file.local_filename, self.directory)
                        unlink(ocrd_file.local_filename)
            # Remove from METS only after the recursion of AlternativeImages
            self.mets.remove_file(file_id)
            return ocrd_file
        except FileNotFoundError as e:
            if not force:
                raise e

    def remove_file_group(self, USE, recursive=False, force=False, keep_files=False,
                          page_recursive=False, page_same_group=False):
        """
        Remove a METS `fileGrp`.

        Arguments:
            USE (string): `@USE` of the METS `fileGrp` to delete
        Keyword Args:
            recursive (boolean): Whether to recursively delete all files in the group
            force (boolean): Continue removing even if group or containing files not found in METS
            keep_files (boolean): When deleting recursively whether to keep files on disk
            page_recursive (boolean): Whether to remove all images referenced in the file
                if the file is a PAGE-XML document.
            page_same_group (boolean): Remove only images in the same file group as the PAGE-XML.
                Has no effect unless ``page_recursive`` is `True`.
        """
        if (not USE.startswith(REGEX_PREFIX)) and (USE not in self.mets.file_groups) and (not force):
            raise Exception("No such fileGrp: %s" % USE)

        file_dirs = []
        if recursive:
            for f in self.mets.find_files(fileGrp=USE):
                self.remove_file(
                    f, force=force, keep_file=keep_files, page_recursive=page_recursive, page_same_group=page_same_group)
                if f.local_filename:
                    f_dir = path.dirname(f.local_filename)
                    if f_dir:
                        file_dirs.append(f_dir)

        self.mets.remove_file_group(USE, force=force, recursive=recursive)

        # PLEASE NOTE: this only removes directories in the workspace if they are empty
        # and named after the fileGrp which is a convention in OCR-D.
        with pushd_popd(self.directory):
            if Path(USE).is_dir() and not listdir(USE):
                Path(USE).rmdir()
            if file_dirs:
                for file_dir in set(file_dirs):
                    if Path(file_dir).is_dir() and not listdir(file_dir):
                        Path(file_dir).rmdir()

    def rename_file_group(self, old, new):
        """
        Rename a METS `fileGrp`.

        Arguments:
            old (string): `@USE` of the METS `fileGrp` to rename
            new (string): `@USE` of the METS `fileGrp` to rename as
        """
        log = getLogger('ocrd.workspace.rename_file_group')

        if old not in self.mets.file_groups:
            raise ValueError(f"No such fileGrp: {old}")
        if new in self.mets.file_groups:
            raise ValueError(f"fileGrp already exists {new}")

        with pushd_popd(self.directory):
            # create workspace dir ``new``
            log.debug("mkdir %s" % new)
            if not Path(new).is_dir():
                Path(new).mkdir()
            local_filename_replacements = {}
            log.debug("Moving files")
            for mets_file in self.mets.find_files(fileGrp=old, local_only=True):
                new_local_filename = old_local_filename = mets_file.local_filename
                assert new_local_filename
                assert old_local_filename
                # Directory part
                new_local_filename = sub(r'^%s/' % old, r'%s/' % new, new_local_filename)
                # File part
                new_local_filename = sub(r'/%s' % old, r'/%s' % new, new_local_filename)
                local_filename_replacements[str(mets_file.local_filename)] = new_local_filename
                # move file from ``old`` to ``new``
                Path(old_local_filename).rename(new_local_filename)
                # change the url of ``mets:file``
                mets_file.local_filename = new_local_filename
                # change the file ID and update structMap
                # change the file ID and update structMap
                new_id = sub(r'^%s' % old, r'%s' % new, mets_file.ID)
                try:
                    next(self.mets.find_files(ID=new_id))
                    log.warning("ID %s already exists, not changing ID while renaming %s -> %s" % (
                        new_id, old_local_filename, new_local_filename))
                except StopIteration:
                    mets_file.ID = new_id
            # change file paths in PAGE-XML imageFilename and filename attributes
            for page_file in self.mets.find_files(mimetype=MIMETYPE_PAGE, local_only=True):
                log.debug("Renaming file references in PAGE-XML %s" % page_file)
                pcgts = page_from_file(page_file)
                changed = False
                for old_local_filename, new_local_filename in local_filename_replacements.items():
                    if pcgts.get_Page().imageFilename == old_local_filename:
                        changed = True
                        log.debug("Rename pc:Page/@imageFilename: %s -> %s" % (old_local_filename, new_local_filename))
                        pcgts.get_Page().imageFilename = new_local_filename
                for ai in pcgts.get_Page().get_AllAlternativeImages():
                    for old_local_filename, new_local_filename in local_filename_replacements.items():
                        if ai.filename == old_local_filename:
                            changed = True
                            log.debug("Rename pc:Page/../AlternativeImage: %s -> %s" % (
                                old_local_filename, new_local_filename))
                            ai.filename = new_local_filename
                if changed:
                    log.debug("PAGE-XML changed, writing %s" % (page_file.local_filename))
                    with open(page_file.local_filename, 'w', encoding='utf-8') as f:
                        f.write(to_xml(pcgts))
            # change the ``USE`` attribute of the fileGrp
            self.mets.rename_file_group(old, new)
            # Remove the old dir
            log.debug("rmdir %s" % old)
            if Path(old).is_dir() and not listdir(old):
                Path(old).rmdir()

    @deprecated_alias(pageId="page_id")
    @deprecated_alias(ID="file_id")
    def add_file(self, file_grp, content=None, **kwargs) -> Union[OcrdFile, ClientSideOcrdFile]:
        """
        Add a file to the :py:class:`ocrd_models.ocrd_mets.OcrdMets` of the workspace.

        Arguments:
            file_grp (string): `@USE` of the METS `fileGrp` to add to
        Keyword Args:
            content (string|bytes): optional content to write to the file
                in the filesystem
            **kwargs: See :py:func:`ocrd_models.ocrd_mets.OcrdMets.add_file`
        Returns:
            a new :py:class:`ocrd_models.ocrd_file.OcrdFile`
        """
        log = getLogger('ocrd.workspace.add_file')
        log.debug(
            'outputfile file_grp=%s local_filename=%s content=%s',
            file_grp,
            kwargs.get('local_filename'),
            content is not None)
        if 'page_id' not in kwargs:
            raise ValueError("workspace.add_file must be passed a 'page_id' kwarg, even if it is None.")
        if content is not None and not kwargs.get('local_filename'):
            raise Exception("'content' was set but no 'local_filename'")

        with pushd_popd(self.directory):
            if kwargs.get('local_filename'):
                # If the local filename has folder components, create those folders
                local_filename_dir = str(kwargs['local_filename']).rsplit('/', 1)[0]
                if local_filename_dir != str(kwargs['local_filename']) and not Path(local_filename_dir).is_dir():
                    makedirs(local_filename_dir, exist_ok=True)

            #  print(kwargs)
            kwargs["pageId"] = kwargs.pop("page_id")
            if "file_id" in kwargs:
                kwargs["ID"] = kwargs.pop("file_id")
            if config.OCRD_EXISTING_OUTPUT == 'OVERWRITE':
                kwargs["force"] = True

            ret = self.mets.add_file(file_grp, **kwargs)

            # content being set implies is_remote==False because METS server
            # does not pass file contents
            if content is not None:
                with open(kwargs['local_filename'], 'wb') as f:
                    if isinstance(content, str):
                        content = bytes(content, 'utf-8')
                    f.write(content)

        return ret

    def save_mets(self):
        """
        Write out the current state of the METS file to the filesystem.
        """
        log = getLogger('ocrd.workspace.save_mets')
        if self.is_remote:
            self.mets.save()
        else:
            log.debug("Saving mets '%s'", self.mets_target)
            if self.automatic_backup:
                WorkspaceBackupManager(self).add()
            with atomic_write(self.mets_target) as f:
                f.write(self.mets.to_xml(xmllint=True).decode('utf-8'))

    def _apply_mets_file(self, filename_or_url: str, fun: Callable):
        if not filename_or_url:
            # avoid "finding" just any file
            raise ValueError("requires non-empty filename or URL")
        with pushd_popd(self.directory):
            if Path(filename_or_url).exists():
                return fun(filename_or_url)
            if image_file := next(self.mets.find_files(local_filename=str(filename_or_url)), None):
                return fun(image_file.local_filename)
            if image_file := next(self.mets.find_files(url=str(filename_or_url)), None):
                return fun(self.download_file(image_file).local_filename)
            with download_temporary_file(filename_or_url) as f:
                return fun(f.name)

    def resolve_image_exif(self, image_url):
        """
        Get the EXIF metadata about an image URL as :py:class:`ocrd_models.ocrd_exif.OcrdExif`

        Args:
            image_url (string) : `@href` (path or URL) of the METS `file` to inspect

        Returns:
            :py:class:`ocrd_models.ocrd_exif.OcrdExif`
        """
        return self._apply_mets_file(image_url, exif_from_filename)

    @deprecated(version='1.0.0', reason="Use workspace.image_from_page and workspace.image_from_segment")
    def resolve_image_as_pil(self, image_url, coords=None):
        """
        Resolve an image URL to a `PIL.Image`.

        Arguments:
            image_url (string): `@href` (path or URL) of the METS `file` to retrieve
        Keyword Args:
            coords (list) : Coordinates of the bounding box to cut from the image

        Returns:
            Full or cropped `PIL.Image`

        """
        return self._resolve_image_as_pil(image_url, coords)

    def _resolve_image_as_pil(self, image_url, coords=None):
        log = getLogger('ocrd.workspace._resolve_image_as_pil')
        pil_image = self._apply_mets_file(image_url, image_from_filename)
        if coords is None:
            return pil_image

        bbox = bbox_from_polygon(coords)
        log.debug("Cutting region %s from %s", bbox, image_url)
        return pil_image.crop(box=bbox)

    def image_from_page(self, page, page_id,
                        fill='background', transparency=False,
                        feature_selector='', feature_filter='', filename=''):
        """Extract an image for a PAGE-XML page from the workspace.

        Args:
            page (:py:class:`ocrd_models.ocrd_page.PageType`): a PAGE `PageType` object
            page_id (string): its `@ID` in the METS physical `structMap`
        Keyword Args:
            fill (string): a `PIL` color specifier, or `background` or `none`
            transparency (boolean): whether to add an alpha channel for masking
            feature_selector (string): a comma-separated list of `@comments` classes
            feature_filter (string): a comma-separated list of `@comments` classes
            filename (string): which file path to use

        Extract a `PIL.Image` from ``page``, either from its `AlternativeImage`
        (if it exists), or from its `@imageFilename` (otherwise). Also crop it,
        if a `Border` exists, and rotate it, if any `@orientation` angle is
        annotated.

        If ``filename`` is given, then among `@imageFilename` and the available
        `AlternativeImage/@filename` images, pick that one, or raise an error.

        If ``feature_selector`` and/or ``feature_filter`` is given, then
        among the `@imageFilename` image and the available AlternativeImages,
        select/filter the richest one which contains all of the selected,
        but none of the filtered features (i.e. `@comments` classes), or
        raise an error.

        (Required and produced features need not be in the same order, so
        ``feature_selector`` is merely a mask specifying Boolean AND, and
        ``feature_filter`` is merely a mask specifying Boolean OR.)

        If the chosen image does not have the feature `"cropped"` yet, but
        a `Border` exists, and unless `"cropped"` is being filtered, then crop it.
        Likewise, if the chosen image does not have the feature `"deskewed"` yet,
        but an `@orientation` angle is annotated, and unless `"deskewed"` is being
        filtered, then rotate it. (However, if `@orientation` is above the
        [-45°,45°] interval, then apply as much transposition as possible first,
        unless `"rotated-90"` / `"rotated-180"` / `"rotated-270"` is being filtered.)

        Cropping uses a polygon mask (not just the bounding box rectangle).
        Areas outside the polygon will be filled according to ``fill``:

        - if `"background"` (the default),
          then fill with the median color of the image;
        - else if `"none"`, then avoid masking polygons where possible
          (i.e. when cropping) or revert to the default (i.e. when rotating)
        - otherwise, use the given color, e.g. `"white"` or `(255,255,255)`.

        Moreover, if ``transparency`` is true, and unless the image already
        has an alpha channel, then add an alpha channel which is fully opaque
        before cropping and rotating. (Thus, unexposed/masked areas will be
        transparent afterwards for consumers that can interpret alpha channels).

        Returns:
            a tuple of
             * the extracted `PIL.Image`,
             * a `dict` with information about the extracted image:

               - `"transform"`: a `Numpy` array with an affine transform which
                   converts from absolute coordinates to those relative to the image,
                   i.e. after cropping to the page's border / bounding box (if any)
                   and deskewing with the page's orientation angle (if any)
               - `"angle"`: the rotation/reflection angle applied to the image so far,
               - `"DPI"`: the pixel density of the original image,
               - `"features"`: the `AlternativeImage` `@comments` for the image, i.e.
                 names of all applied operations that lead up to this result,
             * an :py:class:`ocrd_models.ocrd_exif.OcrdExif` instance associated with
               the original image.

        (The first two can be used to annotate a new `AlternativeImage`,
         or be passed down with :py:meth:`image_from_segment`.)

        Examples:

         * get a raw (colored) but already deskewed and cropped image::

                page_image, page_coords, page_image_info = workspace.image_from_page(
                    page, page_id,
                    feature_selector='deskewed,cropped',
                    feature_filter='binarized,grayscale_normalized')
        """
        def resolver(filename, fun):
            return self._apply_mets_file(filename, fun)
        return image_from_page(resolver, page, page_id,
                               fill=fill,
                               transparency=transparency,
                               feature_selector=feature_selector,
                               feature_filter=feature_filter,
                               filename=filename)

    def image_from_segment(self, segment, parent_image, parent_coords,
                           fill='background', transparency=False,
                           feature_selector='', feature_filter='', filename=''):
        """Extract an image for a PAGE-XML hierarchy segment from its parent's image.

        Args:
            segment (object): a PAGE segment object \
                (i.e. :py:class:`~ocrd_models.ocrd_page.TextRegionType` \
                or :py:class:`~ocrd_models.ocrd_page.TextLineType` \
                or :py:class:`~ocrd_models.ocrd_page.WordType` \
                or :py:class:`~ocrd_models.ocrd_page.GlyphType`)
            parent_image (`PIL.Image`): image of the `segment`'s parent
            parent_coords (dict): a `dict` with information about `parent_image`:

               - `"transform"`: a `Numpy` array with an affine transform which
                 converts from absolute coordinates to those relative to the image,
                 i.e. after applying all operations (starting with the original image)
               - `"angle"`: the rotation/reflection angle applied to the image so far,
               - `"DPI"`: the pixel density of the parent image,
               - `"features"`: the ``AlternativeImage/@comments`` for the image, i.e.
                 names of all operations that lead up to this result, and
        Keyword Args:
            fill (string): a `PIL` color specifier, or `background` or `none`
            transparency (boolean): whether to add an alpha channel for masking
            feature_selector (string): a comma-separated list of ``@comments`` classes
            feature_filter (string): a comma-separated list of ``@comments`` classes

        Extract a `PIL.Image` from `segment`, either from ``AlternativeImage``
        (if it exists), or producing a new image via cropping from `parent_image`
        (otherwise). Pass in `parent_image` and `parent_coords` from the result
        of the next higher-level of this function or from :py:meth:`image_from_page`.

        If ``filename`` is given, then among the available `AlternativeImage/@filename`
        images, pick that one, or raise an error.

        If ``feature_selector`` and/or ``feature_filter`` is given, then
        among the cropped `parent_image` and the available AlternativeImages,
        select/filter the richest one which contains all of the selected,
        but none of the filtered features (i.e. ``@comments`` classes), or
        raise an error.

        (Required and produced features need not be in the same order, so
        `feature_selector` is merely a mask specifying Boolean AND, and
        `feature_filter` is merely a mask specifying Boolean OR.)

        Cropping uses a polygon mask (not just the bounding box rectangle).
        Areas outside the polygon will be filled according to `fill`:

        - if `"background"` (the default),
          then fill with the median color of the image;
        - else if `"none"`, then avoid masking polygons where possible
          (i.e. when cropping) or revert to the default (i.e. when rotating)
        - otherwise, use the given color, e.g. `"white"` or `(255,255,255)`.

        Moreover, if `transparency` is true, and unless the image already
        has an alpha channel, then add an alpha channel which is fully opaque
        before cropping and rotating. (Thus, unexposed/masked areas will be
        transparent afterwards for consumers that can interpret alpha channels).

        When cropping, compensate any ``@orientation`` angle annotated for the
        parent (from parent-level deskewing) by rotating the segment coordinates
        in an inverse transformation (i.e. translation to center, then passive
        rotation, and translation back).

        Regardless, if any ``@orientation`` angle is annotated for the segment
        (from segment-level deskewing), and the chosen image does not have
        the feature `"deskewed"` yet, and unless `"deskewed"` is being filtered,
        then rotate it - compensating for any previous `"angle"`. (However,
        if ``@orientation`` is above the [-45°,45°] interval, then apply as much
        transposition as possible first, unless `"rotated-90"` / `"rotated-180"` /
        `"rotated-270"` is being filtered.)

        Returns:
            a tuple of
             * the extracted `PIL.Image`,
             * a `dict` with information about the extracted image:

               - `"transform"`: a `Numpy` array with an affine transform which
                   converts from absolute coordinates to those relative to the image,
                   i.e. after applying all parent operations, and then cropping to
                   the segment's bounding box, and deskewing with the segment's
                   orientation angle (if any)
               - `"angle"`: the rotation/reflection angle applied to the image so far,
               - `"DPI"`: the pixel density of this image,
               - `"features"`: the ``AlternativeImage/@comments`` for the image, i.e.
                 names of all applied operations that lead up to this result.

        (These can be used to create a new ``AlternativeImage``, or passed down
         for :py:meth:`image_from_segment` calls on lower hierarchy levels.)

        Examples:

         * get a raw (colored) but already deskewed and cropped image::

                image, xywh = workspace.image_from_segment(region,
                    page_image, page_xywh,
                    feature_selector='deskewed,cropped',
                    feature_filter='binarized,grayscale_normalized')
        """
        def resolver(filename, fun):
            return self._apply_mets_file(filename, fun)
        return image_from_segment(resolver, segment,
                                  parent_image, parent_coords,
                                  fill=fill,
                                  transparency=transparency,
                                  feature_selector=feature_selector,
                                  feature_filter=feature_filter,
                                  filename=filename)

    # pylint: disable=redefined-builtin
    def save_image_file(self, image: Image.Image,
                        file_id: str,
                        file_grp: str,
                        file_path: Optional[str] = None,
                        page_id: Optional[str] = None,
                        mimetype: str = 'image/png',
                        force: bool = False) -> str:
        """Store an image in the filesystem and reference it as new file in the METS.

        Args:
            image (PIL.Image): derived image to save
            file_id (string): `@ID` of the METS `file` to use
            file_grp (string): `@USE` of the METS `fileGrp` to use
        Keyword Args:
            file_path (string): `@href` of the METS `file/FLocat` to use.
            page_id (string): `@ID` in the METS physical `structMap` to use
            mimetype (string): MIME type of the image format to serialize as
            force (boolean): whether to replace any existing `file` with that `@ID`

        Serialize the image into the filesystem, and add a `file` for it in the METS.
        Use ``file_grp`` as directory and ``file_id`` concatenated with extension
        based on ``mimetype`` as file name, unless directly passing ``file_path``.

        Returns:
            The (absolute) path of the created file.
        """
        log = getLogger('ocrd.workspace.save_image_file')
        saveargs = {}
        if 'dpi' in image.info:
            saveargs['dpi'] = image.info['dpi']
        image_bytes = io.BytesIO()
        image.save(image_bytes, format=MIME_TO_PIL[mimetype], **saveargs)
        if file_path is None:
            file_path = str(Path(file_grp, '%s%s' % (file_id, MIME_TO_EXT[mimetype])))
        out = self.add_file(
            file_grp,
            file_id=file_id,
            page_id=page_id,
            local_filename=file_path,
            mimetype=mimetype,
            content=image_bytes.getvalue(),
            force=force)
        log.info('created file ID: %s, file_grp: %s, path: %s',
                 file_id, file_grp, out.local_filename)
        return file_path

    def find_files(self, *args, **kwargs):
        """
        Search ``mets:file`` entries in wrapped METS document and yield results.

        Delegator to :py:func:`ocrd_models.ocrd_mets.OcrdMets.find_files`

        Keyword Args:
            **kwargs: See :py:func:`ocrd_models.ocrd_mets.OcrdMets.find_files`
        Returns:
            Generator which yields :py:class:`ocrd_models:ocrd_file:OcrdFile` instantiations
        """
        log = getLogger('ocrd.workspace.find_files')
        log.debug('find files in mets. kwargs=%s' % kwargs)
        if "page_id" in kwargs:
            kwargs["pageId"] = kwargs.pop("page_id")
        if "file_id" in kwargs:
            kwargs["ID"] = kwargs.pop("file_id")
        if "file_grp" in kwargs:
            kwargs["fileGrp"] = kwargs.pop("file_grp")
        with pushd_popd(self.directory):
            return self.mets.find_files(*args, **kwargs)

