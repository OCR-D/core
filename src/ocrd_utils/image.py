import sys

import numpy as np
from PIL import Image, ImageStat, ImageDraw, ImageChops

from .logging import getLogger
from .introspect import membername

# Allow processing of images with up to 1.6bn pixels
# https://github.com/OCR-D/core/issues/735
Image.MAX_IMAGE_PIXELS = 40_000 ** 2

__all__ = [
    'adjust_canvas_to_rotation',
    'adjust_canvas_to_transposition',
    'bbox_from_points',
    'bbox_from_polygon',
    'bbox_from_xywh',
    'coordinates_for_segment',
    'coordinates_of_segment',
    'image_from_filename',
    'image_from_page',
    'image_from_polygon',
    'image_from_segment',
    'points_from_bbox',
    'points_from_polygon',
    'points_from_x0y0x1y1',
    'points_from_xywh',
    'points_from_y0x0y1x1',
    'polygon_from_bbox',
    'polygon_from_points',
    'polygon_from_x0y0x1y1',
    'polygon_from_xywh',
    'polygon_mask',
    'rotate_coordinates',
    'shift_coordinates',
    'scale_coordinates',
    'transform_coordinates',
    'transpose_coordinates',
    'xywh_from_bbox',
    'xywh_from_points',
    'xywh_from_polygon',
]


def _crop(log, name, segment, parent_image, parent_coords, op='cropped', **kwargs):
    """crop a PAGE-XML segment from an image array given its coords and features

    return the resulting image and corresponding coords"""
    from ocrd_models.ocrd_page import BorderType # avoid circular import

    segment_coords = parent_coords.copy()
    # get polygon outline of segment relative to parent image:
    segment_polygon = coordinates_of_segment(segment, parent_image, parent_coords)
    # get relative bounding box:
    segment_bbox = bbox_from_polygon(segment_polygon)
    # get size of the segment in the parent image after cropping
    # (i.e. possibly different from size before rotation at the parent, but
    #  also possibly different from size after rotation below/AlternativeImage):
    segment_xywh = xywh_from_bbox(*segment_bbox)
    # crop, if (still) necessary:
    if (not isinstance(segment, BorderType) or  # always crop below page level
        op not in parent_coords['features']):
        if op == 'recropped':
            log.debug("Recropping %s", name)
        elif isinstance(segment, BorderType):
            log.debug("Cropping %s", name)
            segment_coords['features'] += ',' + op
        # create a mask from the segment polygon:
        segment_image = image_from_polygon(parent_image, segment_polygon, **kwargs)
        # crop to bbox:
        segment_image = crop_image(segment_image, box=segment_bbox)
    else:
        segment_image = parent_image
    # subtract offset from parent in affine coordinate transform:
    # (consistent with image cropping)
    segment_coords['transform'] = shift_coordinates(
        parent_coords['transform'],
        np.array([-segment_bbox[0],
                  -segment_bbox[1]]))
    return segment_image, segment_coords, segment_xywh


def _reflect(log, name, orientation, segment_image, segment_coords, segment_xywh):
    """reflect (rotate by a multiple of 90°) a PAGE-XML segment from an image array given its coords and features

    return the resulting image and corresponding coords"""
    # Transpose in affine coordinate transform:
    # (consistent with image transposition or AlternativeImage below)
    transposition = {
        90: Image.Transpose.ROTATE_90,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_270
    }.get(orientation)  # no default
    segment_coords['transform'] = transpose_coordinates(
        segment_coords['transform'], transposition,
        np.array([0.5 * segment_xywh['w'],
                  0.5 * segment_xywh['h']]))
    segment_xywh['w'], segment_xywh['h'] = adjust_canvas_to_transposition(
        [segment_xywh['w'], segment_xywh['h']], transposition)
    segment_coords['angle'] += orientation
    # transpose, if (still) necessary:
    if not 'rotated-%d' % orientation in segment_coords['features']:
        log.debug("Transposing %s by %d°", name, orientation)
        segment_image = transpose_image(segment_image, transposition)
        segment_coords['features'] += ',rotated-%d' % orientation
    return segment_image, segment_coords, segment_xywh


def _rotate(log, name, skew, segment, segment_image, segment_coords, segment_xywh, **kwargs):
    """rotate (by an arbitrary angle) a PAGE-XML segment from an image array given its coords and features

    since rotation without corner clipping increases the canvas size,
    but non-rectangular polygons may not need the entire new canvas,
    this may involve re-cropping

    rotation itself comprises reflection (multiples of 90°: without
    interpolation or canvas increase) and actual rotation of the
    remaining angle

    return the resulting image and corresponding coords"""
    from ocrd_models.ocrd_page import BorderType # avoid circular import

    # Rotate around center in affine coordinate transform:
    # (consistent with image rotation or AlternativeImage below)
    segment_coords['transform'] = rotate_coordinates(
        segment_coords['transform'], skew,
        np.array([0.5 * segment_xywh['w'],
                  0.5 * segment_xywh['h']]))
    segment_xywh['w'], segment_xywh['h'] = adjust_canvas_to_rotation(
        [segment_xywh['w'], segment_xywh['h']], skew)
    segment_coords['angle'] += skew
    # deskew, if (still) necessary:
    if 'deskewed' not in segment_coords['features']:
        log.debug("Rotating %s by %.2f°", name, skew)
        segment_image = rotate_image(segment_image, skew, **kwargs)
        segment_coords['features'] += ',deskewed'
        if (segment and
            (not isinstance(segment, BorderType) or  # always crop below page level
             'cropped' in segment_coords['features'])):
            # re-crop to new bbox (which may deviate
            # if segment polygon was not a rectangle)
            segment_image, segment_coords, segment_xywh = _crop(
                log, name, segment, segment_image, segment_coords,
                op='recropped', **kwargs)
    elif (segment and
          (not isinstance(segment, BorderType) or  # always crop below page level
           'cropped' in segment_coords['features'])):
        # only shift coordinates as if re-cropping
        segment_polygon = coordinates_of_segment(segment, segment_image, segment_coords)
        segment_bbox = bbox_from_polygon(segment_polygon)
        segment_xywh = xywh_from_bbox(*segment_bbox)
        segment_coords['transform'] = shift_coordinates(
            segment_coords['transform'],
            np.array([-segment_bbox[0],
                      -segment_bbox[1]]))
    return segment_image, segment_coords, segment_xywh


def _scale(log, name, factor, segment_image, segment_coords, segment_xywh, **kwargs):
    """scale a PAGE-XML segment from an image array given its coords and features

    return the resulting image and corresponding coords"""
    # Resize linearly
    segment_coords['transform'] = scale_coordinates(
        segment_coords['transform'], [factor, factor])
    segment_coords['scale'] = segment_coords.setdefault('scale', 1.0) * factor
    segment_xywh['w'] *= factor
    segment_xywh['h'] *= factor
    # resize, if (still) necessary
    if 'scaled' not in segment_coords['features']:
        log.debug("Scaling %s by %.2f", name, factor)
        segment_coords['features'] += ',scaled'
        # FIXME: validate factor against PAGE-XML attributes
        # FIXME: factor should become less precise due to rounding
        segment_image = segment_image.resize((int(segment_image.width * factor),
                                              int(segment_image.height * factor)),
                                             # slowest, but highest quality:
                                             Image.Resampling.BICUBIC)
    return segment_image, segment_coords, segment_xywh


def adjust_canvas_to_rotation(size, angle):
    """Calculate the enlarged image size after rotation.

    Given a numpy array ``size`` of an original canvas (width and height),
    and a rotation angle in degrees counter-clockwise ``angle``,
    calculate the new size which is necessary to encompass the full
    image after rotation.

    Return a numpy array of the enlarged width and height.
    """
    angle = np.deg2rad(angle)
    sin = np.abs(np.sin(angle))
    cos = np.abs(np.cos(angle))
    return np.dot(np.array([[cos, sin],
                            [sin, cos]]),
                  np.array(size))


def adjust_canvas_to_transposition(size, method):
    """Calculate the flipped image size after transposition.

    Given a numpy array ``size`` of an original canvas (width and height),
    and a transposition mode ``method`` (see ``transpose_image``),
    calculate the new size after transposition.

    Return a numpy array of the enlarged width and height.
    """
    if method in [Image.Transpose.ROTATE_90,
                  Image.Transpose.ROTATE_270,
                  Image.Transpose.TRANSPOSE,
                  Image.Transpose.TRANSVERSE]:
        size = size[::-1]
    return size


def bbox_from_points(points):
    """Construct a numeric list representing a bounding box from polygon coordinates in page representation."""
    xys = [[int(p) for p in pair.split(',')] for pair in points.split(' ')]
    return bbox_from_polygon(xys)


def bbox_from_polygon(polygon):
    """Construct a numeric list representing a bounding box from polygon coordinates in numeric list representation."""
    minx = sys.maxsize
    miny = sys.maxsize
    maxx = -sys.maxsize
    maxy = -sys.maxsize
    for xy in polygon:
        if xy[0] < minx:
            minx = xy[0]
        if xy[0] > maxx:
            maxx = xy[0]
        if xy[1] < miny:
            miny = xy[1]
        if xy[1] > maxy:
            maxy = xy[1]
    return minx, miny, maxx, maxy


def bbox_from_xywh(xywh):
    """Convert a bounding box from a numeric dict to a numeric list representation."""
    return (
        xywh['x'],
        xywh['y'],
        xywh['x'] + xywh['w'],
        xywh['y'] + xywh['h']
    )


def coordinates_of_segment(segment, parent_image, parent_coords):
    """Extract the coordinates of a PAGE segment element relative to its parent.

    \b
    Given...
    - ``segment``, a PAGE segment object in absolute coordinates
      (i.e. RegionType / TextLineType / WordType / GlyphType), and
    - ``parent_image``, the PIL.Image of its corresponding parent object
      (i.e. PageType / RegionType / TextLineType / WordType), (not used),
      along with
    - ``parent_coords``, its corresponding affine transformation,
    ...calculate the relative coordinates of the segment within the image.

    That is, apply the given transform to the points annotated in ``segment``.
    The transform encodes (recursively):

    \b
    1. Whenever ``parent_image`` or any of its parents was cropped,
       all points must be shifted by the offset
       (i.e. coordinate system gets translated by the upper left).
    2. Whenever ``parent_image`` or any of its parents was rotated,
       all points must be rotated around the center of that image
       (i.e. coordinate system gets translated by the center in
       opposite direction, rotated purely, and translated back;
       the latter involves an additional offset from the increase
       in canvas size necessary to accommodate all points).

    Return the rounded numpy array of the resulting polygon.
    """
    # get polygon:
    polygon = np.array(polygon_from_points(segment.get_Coords().points))
    # apply affine transform:
    polygon = transform_coordinates(polygon, parent_coords['transform'])
    return np.round(polygon).astype(np.int32)


def polygon_from_points(points):
    """
    Convert polygon coordinates in page representation to polygon coordinates in numeric list representation.
    """
    polygon = []
    for pair in points.split(" "):
        x_y = pair.split(",")
        polygon.append([float(x_y[0]), float(x_y[1])])
    return polygon


def coordinates_for_segment(polygon, parent_image, parent_coords):
    """Convert relative coordinates to absolute.

    \b
    Given...
    - ``polygon``, a numpy array of points relative to
    - ``parent_image``, a PIL.Image (not used), along with
    - ``parent_coords``, its corresponding affine transformation,
    ...calculate the absolute coordinates within the page.

    That is, apply the given transform inversely to ``polygon``
    The transform encodes (recursively):

    \b
    1. Whenever ``parent_image`` or any of its parents was cropped,
       all points must be shifted by the offset in opposite direction
       (i.e. coordinate system gets translated by the upper left).
    2. Whenever ``parent_image`` or any of its parents was rotated,
       all points must be rotated around the center of that image in
       opposite direction
       (i.e. coordinate system gets translated by the center in
       opposite direction, rotated purely, and translated back;
       the latter involves an additional offset from the increase
       in canvas size necessary to accommodate all points).

    Return the rounded numpy array of the resulting polygon.
    """
    polygon = np.array(polygon, dtype=np.float32)  # avoid implicit type cast problems
    # apply inverse of affine transform:
    inv_transform = np.linalg.inv(parent_coords['transform'])
    polygon = transform_coordinates(polygon, inv_transform)
    return np.round(polygon).astype(np.int32)


def polygon_mask(image, coordinates):
    """"Create a mask image of a polygon.

    Given a PIL.Image ``image`` (merely for dimensions), and
    a numpy array ``polygon`` of relative coordinates into the image,
    create a new image of the same size with black background, and
    fill everything inside the polygon hull with white.

    Return the new PIL.Image.
    """
    mask = Image.new('L', image.size, 0)
    coordinates = list(map(tuple, coordinates))
    ImageDraw.Draw(mask).polygon(coordinates, outline=0, fill=255)
    return mask


def rotate_coordinates(transform, angle, orig=np.array([0, 0])):
    """Compose an affine coordinate transformation with a passive rotation.

    Given a numpy array ``transform`` of an existing transformation
    matrix in homogeneous (3d) coordinates, and a rotation angle in
    degrees counter-clockwise ``angle``, as well as a numpy array
    ``orig`` of the center of rotation, calculate the affine
    coordinate transform corresponding to the composition of both
    transformations. (This entails translation to the center, followed
    by pure rotation, and subsequent translation back. However, since
    rotation necessarily increases the bounding box, and thus image size,
    do not translate back the same amount, but to the enlarged offset.)

    Return a numpy array of the resulting affine transformation matrix.
    """
    LOG = getLogger('ocrd.utils.coords.rotate_coordinates')
    rad = np.deg2rad(angle)
    cos = np.cos(rad)
    sin = np.sin(rad)
    # get rotation matrix for passive rotation:
    rot = np.array([[+cos, sin, 0],
                    [-sin, cos, 0],
                    [0, 0, 1]])
    # shift to center of rotation
    transform = shift_coordinates(transform, -orig)
    # apply pure rotation
    LOG.debug('rotating coordinates by %.2f° around %s', angle, str(orig))
    transform = np.dot(rot, transform)
    # shift back
    transform = shift_coordinates(
        transform,
        #orig)
        # the image (bounding box) increases with rotation,
        # so we must translate back to the new upper left:
        adjust_canvas_to_rotation(orig, angle))
    return transform


def rotate_image(image, angle, fill='background', transparency=False):
    """"Rotate an image, enlarging and filling with background.

    Given a PIL.Image ``image`` and a rotation angle in degrees
    counter-clockwise ``angle``, rotate the image, increasing its
    size at the margins accordingly, and filling everything outside
    the original image according to ``fill``:

    \b
    - if ``background`` (the default),
      then use the median color of the image;
    - otherwise use the given color, e.g. ``'white'`` or (255,255,255).

    Moreover, if ``transparency`` is true, then add an alpha channel
    fully opaque (i.e. everything outside the original image will
    be transparent for those that can interpret alpha channels).
    (This is true for images which already have an alpha channel,
    regardless of the setting used.)

    Return a new PIL.Image.
    """
    LOG = getLogger('ocrd.utils.rotate_image')
    LOG.debug('rotating image by %.2f°', angle)
    if transparency and image.mode in ['RGB', 'L']:
        # ensure no information is lost by adding transparency channel
        # initialized to fully opaque (so cropping and rotation will
        # expose areas as transparent):
        image = image.copy()
        image.putalpha(255)
    if fill is None or fill in ['background', 'none']:
        background = ImageStat.Stat(image)
        if len(background.bands) > 1:
            background = background.median
            if image.mode in ['RGBA', 'LA']:
                background[-1] = 0  # fully transparent
            background = tuple(background)
        else:
            background = background.median[0]
    else:
        background = fill
    new_image = image.rotate(angle,
                             expand=True,
                             #resample=Image.BILINEAR,
                             fillcolor=background)
    if new_image.mode in ['LA']:
        # workaround for #1600 (bug in LA support which
        # causes areas fully transparent before rotation
        # to be filled with black here):
        image = new_image
        new_image = Image.new(image.mode, image.size, background)
        new_image.paste(image, mask=image.getchannel('A'))
    return new_image


def shift_coordinates(transform, offset):
    """Compose an affine coordinate transformation with a translation.

    Given a numpy array ``transform`` of an existing transformation
    matrix in homogeneous (3d) coordinates, and a numpy array
    ``offset`` of the translation vector, calculate the affine
    coordinate transform corresponding to the composition of both
    transformations.

    Return a numpy array of the resulting affine transformation matrix.
    """
    LOG = getLogger('ocrd.utils.coords.shift_coordinates')
    LOG.debug('shifting coordinates by %s', str(offset))
    shift = np.eye(3)
    shift[0, 2] = offset[0]
    shift[1, 2] = offset[1]
    return np.dot(shift, transform)


def scale_coordinates(transform, factors):
    """Compose an affine coordinate transformation with a proportional scaling.
    Given a numpy array ``transform`` of an existing transformation
    matrix in homogeneous (3d) coordinates, and a numpy array
    ``factors`` of the scaling factors, calculate the affine
    coordinate transform corresponding to the composition of both
    transformations.

    Return a numpy array of the resulting affine transformation matrix.
    """
    LOG = getLogger('ocrd.utils.coords.scale_coordinates')
    LOG.debug('scaling coordinates by %s', str(factors))
    scale = np.eye(3)
    scale[0, 0] = factors[0]
    scale[1, 1] = factors[1]
    return np.dot(scale, transform)


def transform_coordinates(polygon, transform=None):
    """Apply an affine transformation to a set of points.
    Augment the 2d numpy array of points ``polygon`` with a an extra
    column of ones (homogeneous coordinates), then multiply with
    the transformation matrix ``transform`` (or the identity matrix),
    and finally remove the extra column from the result.
    """
    if transform is None:
        transform = np.eye(3)
    polygon = np.insert(polygon, 2, 1, axis=1)  # make 3d homogeneous coordinates
    polygon = np.dot(transform, polygon.T).T
    # ones = polygon[:,2]
    # assert np.all(np.array_equal(ones, np.clip(ones, 1 - 1e-2, 1 + 1e-2))), \
    #     'affine transform failed' # should never happen
    polygon = np.delete(polygon, 2, axis=1)  # remove z coordinate again
    return polygon


def transpose_coordinates(transform, method, orig=np.array([0, 0])):
    """"Compose an affine coordinate transformation with a transposition (i.e. flip or rotate in 90° multiples).

    \b
    Given a numpy array ``transform`` of an existing transformation
    matrix in homogeneous (3d) coordinates, a transposition mode ``method``,
    as well as a numpy array ``orig`` of the center of the image,
    calculate the affine coordinate transform corresponding to the composition
    of both transformations, which is respectively:
    - ``PIL.Image.Transpose.FLIP_LEFT_RIGHT``:
      entails translation to the center, followed by pure reflection
      about the y-axis, and subsequent translation back
    - ``PIL.Image.Transpose.FLIP_TOP_BOTTOM``:
      entails translation to the center, followed by pure reflection
      about the x-axis, and subsequent translation back
    - ``PIL.Image.Transpose.ROTATE_180``:
      entails translation to the center, followed by pure reflection
      about the origin, and subsequent translation back
    - ``PIL.Image.Transpose.ROTATE_90``:
      entails translation to the center, followed by pure rotation
      by 90° counter-clockwise, and subsequent translation back
    - ``PIL.Image.Transpose.ROTATE_270``:
      entails translation to the center, followed by pure rotation
      by 270° counter-clockwise, and subsequent translation back
    - ``PIL.Image.Transpose.TRANSPOSE``:
      entails translation to the center, followed by pure rotation
      by 90° counter-clockwise and pure reflection about the x-axis,
      and subsequent translation back
    - ``PIL.Image.Transpose.TRANSVERSE``:
      entails translation to the center, followed by pure rotation
      by 90° counter-clockwise and pure reflection about the y-axis,
      and subsequent translation back

    Return a numpy array of the resulting affine transformation matrix.
    """
    LOG = getLogger('ocrd.utils.coords.transpose_coordinates')
    LOG.debug('transposing coordinates with %s around %s', membername(Image, method), str(orig))
    # get rotation matrix for passive rotation/reflection:
    rot90 = np.array([[0, 1, 0],
                      [-1, 0, 0],
                      [0, 0, 1]])
    reflx = np.array([[1, 0, 0],
                      [0, -1, 0],
                      [0, 0, 1]])
    refly = np.array([[-1, 0, 0],
                      [0, 1, 0],
                      [0, 0, 1]])
    transform = shift_coordinates(transform, -orig)
    operations = {
        Image.Transpose.FLIP_LEFT_RIGHT: [refly],
        Image.Transpose.FLIP_TOP_BOTTOM: [reflx],
        Image.Transpose.ROTATE_180: [reflx, refly],
        Image.Transpose.ROTATE_90: [rot90],
        Image.Transpose.ROTATE_270: [rot90, reflx, refly],
        Image.Transpose.TRANSPOSE: [rot90, reflx],
        Image.Transpose.TRANSVERSE: [rot90, refly]
    }.get(method)  # no default
    for operation in operations:
        transform = np.dot(operation, transform)
    transform = shift_coordinates(
        transform,
        # the image (bounding box) may flip with transposition,
        # so we must translate back to the new upper left:
        adjust_canvas_to_transposition(orig, method))
    return transform


def transpose_image(image, method):
    """"Transpose (i.e. flip or rotate in 90° multiples) an image.

    \b
    Given a PIL.Image ``image`` and a transposition mode ``method``,
    apply the respective operation:
    - ``PIL.Image.Transpose.FLIP_LEFT_RIGHT``:
      all pixels get mirrored at half the width of the image
    - ``PIL.Image.Transpose.FLIP_TOP_BOTTOM``:
      all pixels get mirrored at half the height of the image
    - ``PIL.Image.Transpose.ROTATE_180``:
      all pixels get mirrored at both, the width and half the height
      of the image,
      i.e. the image gets rotated by 180° counter-clockwise
    - ``PIL.Image.Transpose.ROTATE_90``:
      rows become columns (but counted from the right) and
      columns become rows,
      i.e. the image gets rotated by 90° counter-clockwise;
      width becomes height and vice versa
    - ``PIL.Image.Transpose.ROTATE_270``:
      rows become columns and
      columns become rows (but counted from the bottom),
      i.e. the image gets rotated by 270° counter-clockwise;
      width becomes height and vice versa
    - ``PIL.Image.Transpose.TRANSPOSE``:
      rows become columns and vice versa,
      i.e. all pixels get mirrored at the main diagonal;
      width becomes height and vice versa
    - ``PIL.Image.Transpose.TRANSVERSE``:
      rows become columns (but counted from the right) and
      columns become rows (but counted from the bottom),
      i.e. all pixels get mirrored at the opposite diagonal;
      width becomes height and vice versa

    Return a new PIL.Image.
    """
    LOG = getLogger('ocrd.utils.transpose_image')
    LOG.debug('transposing image with %s', membername(Image, method))
    return image.transpose(method)


def crop_image(image, box=None):
    """"Crop an image to a rectangle, filling with background.

    Given a PIL.Image ``image`` and a list ``box`` of the bounding
    rectangle relative to the image, crop at the box coordinates,
    filling everything outside ``image`` with the background.
    (This covers the case where ``box`` indexes are negative or
    larger than ``image`` width/height. PIL.Image.crop would fill
    with black.) Since ``image`` is not necessarily binarized yet,
    determine the background from the median color (instead of
    white).

    Return a new PIL.Image.
    """
    LOG = getLogger('ocrd.utils.crop_image')
    if not box:
        box = (0, 0, image.width, image.height)
    elif box[0] < 0 or box[1] < 0 or box[2] > image.width or box[3] > image.height:
        # (It should be invalid in PAGE-XML to extend beyond parents.)
        LOG.warning('crop coordinates (%s) exceed image (%dx%d)',
                    str(box), image.width, image.height)
    LOG.debug('cropping image to %s', str(box))
    xywh = xywh_from_bbox(*box)
    poly = polygon_from_bbox(*box)
    background = ImageStat.Stat(image, mask=polygon_mask(image, poly))
    if len(background.bands) > 1:
        background = tuple(background.median)
    else:
        background = background.median[0]
    new_image = Image.new(image.mode, (xywh['w'], xywh['h']),
                          background)  # or 'white'
    new_image.paste(image, (-xywh['x'], -xywh['y']))
    return new_image


def image_from_page(resolver, page, page_id,
                    fill='background', transparency=False,
                    feature_selector='', feature_filter='', filename=''):
    """Extract an image for a PAGE-XML page from the filesystem.

    Args:
        resolver: a function with two arguments, the unresolved (relative) filename \
            and the function to be applied on it, which returns the given function's \
            result on the resolved filename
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

            def resolver(filename, fun):
                return fun(Path(filename).resolve())
            page_image, page_coords, page_image_info = image_from_page(
                resolver,
                page, page_id,
                feature_selector='deskewed,cropped',
                feature_filter='binarized,grayscale_normalized')
    """
    from ocrd_modelfactory import exif_from_filename # avoid circular import

    log = getLogger('ocrd_utils.image_from_page')
    page_image_info = resolver(page.imageFilename, exif_from_filename)
    page_image = resolver(page.imageFilename, image_from_filename)
    page_coords = {}
    # use identity as initial affine coordinate transform:
    page_coords['transform'] = np.eye(3)
    # interim bbox (updated with each change to the transform):
    page_xywh = {'x': 0, 'y': 0,
                 'w': page_image.width, 'h': page_image.height}

    border = page.get_Border()
    # page angle: PAGE @orientation is defined clockwise,
    # whereas PIL/ndimage rotation is in mathematical direction:
    page_coords['angle'] = -(page.get_orientation() or 0)
    # map angle from (-180,180] to [0,360], and partition into multiples of 90;
    # but avoid unnecessary large remainders, i.e. split symmetrically:
    orientation = (page_coords['angle'] + 45) % 360
    orientation = orientation - (orientation % 90)
    skew = (page_coords['angle'] % 360) - orientation
    skew = 180 - (180 - skew) % 360  # map to [-45,45]
    page_coords['angle'] = 0  # nothing applied yet (depends on filters)
    log.debug("page '%s' has %s orientation=%d skew=%.2f",
              page_id, "border," if border else "", orientation, skew)
    if page_image_info.resolution != 1:
        dpi = page_image_info.resolution
        if page_image_info.resolutionUnit == 'cm':
            dpi = round(dpi * 2.54)
        dpi = int(dpi)
        log.debug("page '%s' images will use %d DPI from image meta-data", page_id, dpi)
        page_coords['DPI'] = dpi

    # initialize AlternativeImage@comments classes as empty:
    page_coords['features'] = ''
    best_image = None
    alternative_images = page.get_AlternativeImage()
    if alternative_images:
        # (e.g. from page-level cropping, binarization, deskewing or despeckling)
        best_features = set()
        auto_features = {'cropped', 'deskewed', 'rotated-90', 'rotated-180', 'rotated-270'}
        # search to the end, because by convention we always append,
        # and among multiple satisfactory images we want the most recent,
        # but also ensure that we get the richest feature set, i.e. most
        # of those features that we cannot reproduce automatically below
        for alternative_image in alternative_images:
            if filename and filename != alternative_image.filename:
                continue
            features = alternative_image.get_comments()
            if not features:
                log.warning("AlternativeImage %d for page '%s' does not have any feature attributes",
                            alternative_images.index(alternative_image) + 1, page_id)
                features = ''
            featureset = set(features.split(','))
            if (all(feature in featureset
                    for feature in feature_selector.split(',') if feature) and
                not any(feature in featureset
                        for feature in feature_filter.split(',') if feature) and
                len(featureset.difference(auto_features)) >=
                len(best_features.difference(auto_features))):
                best_features = featureset
                best_image = alternative_image
        if best_image:
            log.debug("Using AlternativeImage %d %s for page '%s'",
                      alternative_images.index(best_image) + 1,
                      best_features, page_id)
            page_image = resolver(best_image.get_filename(), image_from_filename)
            page_coords['features'] = best_image.get_comments()  # including duplicates

    # adjust the coord transformation to the steps applied on the image,
    # and apply steps on the existing image in case it is missing there,
    # but traverse all steps (crop/reflect/rotate) in a particular order:
    # - existing image features take priority (in the order annotated),
    # - next is cropping (if necessary but not already applied),
    # - next is reflection (if necessary but not already applied),
    # - next is rotation (if necessary but not already applied).
    # This helps deal with arbitrary workflows (e.g. crop then deskew,
    # or deskew then crop), regardless of where images are generated.
    alternative_image_features = page_coords['features'].split(',')
    for duplicate_feature in set([feature for feature in alternative_image_features
                                  # features relevant in reconstructing coordinates:
                                  if (feature in ['cropped', 'deskewed', 'rotated-90',
                                                  'rotated-180', 'rotated-270'] and
                                      alternative_image_features.count(feature) > 1)]):
        log.error("Duplicate feature %s in AlternativeImage for page '%s'",
                  duplicate_feature, page_id)
    for i, feature in enumerate(alternative_image_features +
                                (['cropped']
                                 if (border and
                                     'cropped' not in alternative_image_features and
                                     'cropped' not in feature_filter.split(','))
                                 else []) +
                                (['rotated-%d' % orientation]
                                 if (orientation and
                                     'rotated-%d' % orientation not in alternative_image_features and
                                     'rotated-%d' % orientation not in feature_filter.split(','))
                                 else []) +
                                (['deskewed']
                                 if (skew and
                                     'deskewed' not in alternative_image_features and
                                     'deskewed' not in feature_filter.split(','))
                                 else []) +
                                # not a feature to be added, but merely as a fallback position
                                # to always enter loop at i == len(alternative_image_features)
                                ['_check']):
        # image geometry vs feature consistency can only be checked
        # after all features on the existing AlternativeImage have
        # been adjusted for in the transform, and when there is a mismatch,
        # additional steps applied here would only repeat the respective
        # error message; so we only check once at the boundary between
        # existing and new features
        # FIXME we should check/enforce consistency when _adding_ AlternativeImage
        if (i == len(alternative_image_features) and
            not (page_xywh['w'] - 2 < page_image.width < page_xywh['w'] + 2 and
                 page_xywh['h'] - 2 < page_image.height < page_xywh['h'] + 2)):
            log.error('page "%s" image (%s; %dx%d) has not been cropped properly (%dx%d)',
                      page_id, page_coords['features'],
                      page_image.width, page_image.height,
                      page_xywh['w'], page_xywh['h'])
        name = "%s for page '%s'" % ("AlternativeImage" if best_image
                                     else "original image", page_id)
        # adjust transform to feature, and ensure feature is applied to image
        if feature == 'cropped':
            page_image, page_coords, page_xywh = _crop(
                log, name, border, page_image, page_coords,
                fill=fill, transparency=transparency)
        elif feature == 'rotated-%d' % orientation:
            page_image, page_coords, page_xywh = _reflect(
                log, name, orientation, page_image, page_coords, page_xywh)
        elif feature == 'deskewed':
            page_image, page_coords, page_xywh = _rotate(
                log, name, skew, border, page_image, page_coords, page_xywh,
                fill=fill, transparency=transparency)

    # verify constraints again:
    if filename and not getattr(page_image, 'filename', '').endswith(filename):
        raise Exception('Found no AlternativeImage that satisfies all requirements ' +
                        'filename="%s" in page "%s"' % (
                            filename, page_id))
    if (not all(feature in page_coords['features']
                for feature in feature_selector.split(',') if feature) or
        any(feature in page_coords['features']
            for feature in feature_filter.split(',') if feature)):
        raise Exception('Found no AlternativeImage that satisfies all requirements' +
                        ' selector="%s"' % feature_selector +
                        ' filter="%s"' % feature_filter +
                        ' in page "%s"' % page_id)
    # ensure DPI will be set in image meta-data again
    if 'DPI' in page_coords:
        dpi = page_coords['DPI']
        if 'dpi' not in page_image.info:
            page_image.info['dpi'] = (dpi, dpi)
    return page_image, page_coords, page_image_info


def image_from_filename(filename):
    pil_image = Image.open(filename)
    pil_image.load()  # alloc and give up the FD

    # Pillow does not properly support higher color depths
    # (e.g. 16-bit or 32-bit or floating point grayscale),
    # clipping its dynamic range to the lower 8-bit in
    # many operations (including paste, putalpha, ImageStat...),
    # even including conversion.
    # Cf. Pillow#3011 Pillow#3159 Pillow#3838 (still open in 8.0)
    # So to be on the safe side, we must re-quantize these
    # to 8-bit via numpy (conversion to/from which fortunately
    # seems to work reliably):
    if (pil_image.mode.startswith('I') or
        pil_image.mode.startswith('F')):
        log = getLogger('ocrd_utils.image_from_filename')
        arr_image = np.array(pil_image)
        if arr_image.dtype.kind == 'i':
            # signed integer is *not* trustworthy in this context
            # (usually a mistake in the array interface)
            log.debug('Casting image "%s" from signed to unsigned', filename)
            arr_image.dtype = np.dtype('u' + arr_image.dtype.name)
        if arr_image.dtype.kind == 'u':
            # integer needs to be scaled linearly to 8 bit
            # of course, an image might actually have some lower range
            # (e.g. 10-bit in I;16 or 20-bit in I or 4-bit in L),
            # but that would be guessing anyway, so here don't
            # make assumptions on _scale_, just reduce _precision_
            log.debug('Reducing image "%s" from depth %d bit to 8 bit',
                      filename, arr_image.dtype.itemsize * 8)
            arr_image = arr_image >> 8 * (arr_image.dtype.itemsize-1)
            arr_image = arr_image.astype(np.uint8)
        elif arr_image.dtype.kind == 'f':
            # float needs to be scaled from [0,1.0] to [0,255]
            log.debug('Reducing image "%s" from floating point to 8 bit',
                      filename)
            arr_image *= 255
            arr_image = arr_image.astype(np.uint8)
        pil_image = Image.fromarray(arr_image)
    return pil_image


def image_from_polygon(image, polygon, fill='background', transparency=False):
    """"Mask an image with a polygon.

    Given a PIL.Image ``image`` and a numpy array ``polygon``
    of relative coordinates into the image, fill everything
    outside the polygon hull to a color according to ``fill``:

    - if ``none`` then do not touch the colour channels at all,
    - else if ``background`` (the default),
      then use the median color of the image;
    - otherwise use the given color, e.g. ``'white'`` or (255,255,255).

    Moreover, if ``transparency`` is true, then add an alpha channel
    from the polygon mask (i.e. everything outside the polygon will
    be transparent, for those consumers that can interpret alpha channels).
    Images which already have an alpha channel will have it shrunk
    from the polygon mask (i.e. everything outside the polygon will
    be transparent, in addition to existing transparent pixels).

    Return a new PIL.Image.
    """
    if fill == 'none' or fill is None:
        new_image = image.copy()
    else:
        mask = polygon_mask(image, polygon)
        if fill == 'background':
            background = ImageStat.Stat(image, mask=mask)
            if len(background.bands) > 1:
                background = tuple(background.median)
            else:
                background = background.median[0]
        else:
            background = fill
        new_image = Image.new(image.mode, image.size, background)
        new_image.paste(image, mask=mask)
    # ensure no information is lost by a adding transparency channel
    # initialized to fully transparent outside the polygon mask
    # (so consumers do not have to rely on background estimation,
    #  which can fail on foreground-dominated segments, or white,
    #  which can be inconsistent on unbinarized images):
    if image.mode in ['RGBA', 'LA']:
        # ensure transparency maximizes (i.e. parent mask AND mask):
        mask = ImageChops.darker(mask, image.getchannel('A'))  # min opaque
        new_image.putalpha(mask)
    elif transparency and image.mode in ['RGB', 'L']:
        # introduce transparency:
        new_image.putalpha(mask)
    return new_image


def image_from_segment(
        resolver,
        segment,
        parent_image,
        parent_coords,
        fill='background',
        transparency=False,
        feature_selector='',
        feature_filter='',
        filename='',
):
    """Extract an image for a PAGE-XML hierarchy segment from its parent's image.

    Args:
        resolver: a function with two arguments, the unresolved (relative) filename \
            and the function to be applied on it, which returns the given function's \
            result on the resolved filename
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

            def resolver(filename, fun):
                return fun(Path(filename).resolve())
            image, xywh = image_from_segment(resolver,
                region,
                page_image, page_xywh,
                feature_selector='deskewed,cropped',
                feature_filter='binarized,grayscale_normalized')
    """
    log = getLogger('ocrd_utils.image_from_segment')
    # note: We should mask overlapping neighbouring segments here,
    # but finding the right clipping rules can be difficult if operating
    # on the raw (non-binary) image data alone: for each intersection, it
    # must be decided which one of either segment or neighbour to assign,
    # e.g. an ImageRegion which properly contains our TextRegion should be
    # completely ignored, but an ImageRegion which is properly contained
    # in our TextRegion should be completely masked, while partial overlap
    # may be more difficult to decide. On the other hand, on the binary image,
    # we can use connected component analysis to mask foreground areas which
    # originate in the neighbouring regions. But that would introduce either
    # the assumption that the input has already been binarized, or a dependency
    # on some ad-hoc binarization method. Thus, it is preferable to use
    # a dedicated processor for this (which produces clipped AlternativeImage
    # or reduced polygon coordinates).
    segment_image, segment_coords, segment_xywh = _crop(
        log, "parent image for segment '%s'" % segment.id,
        segment, parent_image, parent_coords,
        fill=fill, transparency=transparency)

    # Semantics of missing @orientation at region level could be either
    # - inherited from page level: same as line or word level (no @orientation),
    # - zero (unrotate page angle): different from line or word level (because
    #   otherwise deskewing would never have an effect on lines and words)
    # The PAGE specification is silent here (but does generally not concern itself
    # much with AlternativeImage coordinate consistency).
    # Since our (generateDS-backed) ocrd_page supports the zero/none distinction,
    # we choose the former (i.e. None is inheritance).
    if 'orientation' in segment.__dict__ and segment.get_orientation() is not None:
        # region angle: PAGE @orientation is defined clockwise,
        # whereas PIL/ndimage rotation is in mathematical direction:
        angle = -segment.get_orientation()
        # @orientation is always absolute; if higher levels
        # have already rotated, then we must compensate:
        angle -= parent_coords['angle']
        # map angle from (-180,180] to [0,360], and partition into multiples of 90;
        # but avoid unnecessary large remainders, i.e. split symmetrically:
        orientation = (angle + 45) % 360
        orientation = orientation - (orientation % 90)
        skew = (angle % 360) - orientation
        skew = 180 - (180 - skew) % 360  # map to [-45,45]
        log.debug("segment '%s' has orientation=%d skew=%.2f",
                  segment.id, orientation, skew)
    else:
        orientation = 0
        skew = 0
    segment_coords['angle'] = parent_coords['angle']  # nothing applied yet (depends on filters)
    if 'DPI' in parent_coords:
        segment_coords['DPI'] = parent_coords['DPI']  # not rescaled yet

    # initialize AlternativeImage@comments classes from parent, except
    # for those operations that can apply on multiple hierarchy levels:
    segment_coords['features'] = ','.join(
        [feature for feature in parent_coords['features'].split(',')
         if feature in ['binarized', 'grayscale_normalized',
                        'despeckled', 'dewarped']])

    best_image = None
    alternative_images = segment.get_AlternativeImage()
    if alternative_images:
        # (e.g. from segment-level cropping, binarization, deskewing or despeckling)
        best_features = set()
        auto_features = {'cropped', 'deskewed', 'rotated-90', 'rotated-180', 'rotated-270'}
        # search to the end, because by convention we always append,
        # and among multiple satisfactory images we want the most recent,
        # but also ensure that we get the richest feature set, i.e. most
        # of those features that we cannot reproduce automatically below
        for alternative_image in alternative_images:
            if filename and filename != alternative_image.filename:
                continue
            features = alternative_image.get_comments()
            if not features:
                log.warning("AlternativeImage %d for segment '%s' does not have any feature attributes",
                            alternative_images.index(alternative_image) + 1, segment.id)
                features = ''
            featureset = set(features.split(','))
            if (all(feature in featureset
                    for feature in feature_selector.split(',') if feature) and
                not any(feature in featureset
                        for feature in feature_filter.split(',') if feature) and
                len(featureset.difference(auto_features)) >=
                len(best_features.difference(auto_features))):
                best_features = featureset
                best_image = alternative_image
        if best_image:
            log.debug("Using AlternativeImage %d %s for segment '%s'",
                      alternative_images.index(best_image) + 1,
                      best_features, segment.id)
            segment_image = resolver(alternative_image.get_filename(), image_from_filename)
            segment_coords['features'] = best_image.get_comments()  # including duplicates

    alternative_image_features = segment_coords['features'].split(',')
    for duplicate_feature in set([feature for feature in alternative_image_features
                                  # features relevant in reconstructing coordinates:
                                  if (feature in ['deskewed', 'rotated-90',
                                                  'rotated-180', 'rotated-270'] and
                                      alternative_image_features.count(feature) > 1)]):
        log.error("Duplicate feature %s in AlternativeImage for segment '%s'",
                  duplicate_feature, segment.id)
    for i, feature in enumerate(alternative_image_features +
                                (['rotated-%d' % orientation]
                                 if (orientation and
                                     'rotated-%d' % orientation not in alternative_image_features and
                                     'rotated-%d' % orientation not in feature_filter.split(','))
                                 else []) +
                                (['deskewed']
                                 if (skew and
                                     'deskewed' not in alternative_image_features and
                                     'deskewed' not in feature_filter.split(','))
                                 else []) +
                                # not a feature to be added, but merely as a fallback position
                                # to always enter loop at i == len(alternative_image_features)
                                ['_check']):
        # image geometry vs feature consistency can only be checked
        # after all features on the existing AlternativeImage have
        # been adjusted for in the transform, and when there is a mismatch,
        # additional steps applied here would only repeat the respective
        # error message; so we only check once at the boundary between
        # existing and new features
        # FIXME we should enforce consistency here (i.e. split into transposition
        #       and minimal rotation, rotation always reshapes, rescaling never happens)
        # FIXME: inconsistency currently unavoidable with line-level dewarping (which increases height)
        if (i == len(alternative_image_features) and
            not (segment_xywh['w'] - 2 < segment_image.width < segment_xywh['w'] + 2 and
                 segment_xywh['h'] - 2 < segment_image.height < segment_xywh['h'] + 2)):
            log.error('segment "%s" image (%s; %dx%d) has not been cropped properly (%dx%d)',
                      segment.id, segment_coords['features'],
                      segment_image.width, segment_image.height,
                      segment_xywh['w'], segment_xywh['h'])
        name = "%s for segment '%s'" % ("AlternativeImage" if best_image
                                        else "parent image", segment.id)
        # adjust transform to feature, and ensure feature is applied to image
        if feature == 'rotated-%d' % orientation:
            segment_image, segment_coords, segment_xywh = _reflect(
                log, name, orientation, segment_image, segment_coords, segment_xywh)
        elif feature == 'deskewed':
            segment_image, segment_coords, segment_xywh = _rotate(
                log, name, skew, segment, segment_image, segment_coords, segment_xywh,
                fill=fill, transparency=transparency)

    # verify constraints again:
    if filename and not getattr(segment_image, 'filename', '').endswith(filename):
        raise Exception('Found no AlternativeImage that satisfies all requirements ' +
                        'filename="%s" in segment "%s"' % (
                            filename, segment.id))
    if (not all(feature in segment_coords['features']
                for feature in feature_selector.split(',') if feature) or
        any(feature in segment_coords['features']
            for feature in feature_filter.split(',') if feature)):
        raise Exception('Found no AlternativeImage that satisfies all requirements' +
                        ' selector="%s"' % feature_selector +
                        ' filter="%s"' % feature_filter +
                        ' in segment "%s"' % segment.id)
    # ensure DPI will be set in image meta-data again
    if 'DPI' in segment_coords:
        dpi = segment_coords['DPI']
        if 'dpi' not in segment_image.info:
            segment_image.info['dpi'] = (dpi, dpi)
    return segment_image, segment_coords


def points_from_bbox(minx, miny, maxx, maxy):
    """Construct polygon coordinates in page representation from a numeric list representing a bounding box."""
    return "%i,%i %i,%i %i,%i %i,%i" % (
        minx, miny, maxx, miny, maxx, maxy, minx, maxy)


def points_from_polygon(polygon):
    """Convert polygon coordinates from a numeric list representation to a page representation."""
    return " ".join("%i,%i" % (x, y) for x, y in polygon)


def points_from_xywh(box):
    """
    Construct polygon coordinates in page representation from numeric dict representing a bounding box.
    """
    x, y, w, h = box['x'], box['y'], box['w'], box['h']
    # tesseract uses a different region representation format
    return "%i,%i %i,%i %i,%i %i,%i" % (
        x, y,
        x + w, y,
        x + w, y + h,
        x, y + h
    )


def points_from_y0x0y1x1(yxyx):
    """
    Construct a polygon representation from a rectangle described as a list [y0, x0, y1, x1]
    """
    y0 = yxyx[0]
    x0 = yxyx[1]
    y1 = yxyx[2]
    x1 = yxyx[3]
    return "%s,%s %s,%s %s,%s %s,%s" % (
        x0, y0,
        x1, y0,
        x1, y1,
        x0, y1
    )


def points_from_x0y0x1y1(xyxy):
    """
    Construct a polygon representation from a rectangle described as a list [x0, y0, x1, y1]
    """
    x0 = xyxy[0]
    y0 = xyxy[1]
    x1 = xyxy[2]
    y1 = xyxy[3]
    return "%s,%s %s,%s %s,%s %s,%s" % (
        x0, y0,
        x1, y0,
        x1, y1,
        x0, y1
    )


def polygon_from_bbox(minx, miny, maxx, maxy):
    """Construct polygon coordinates in numeric list representation from a numeric list representing a bounding box."""
    return [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy]]


def polygon_from_x0y0x1y1(x0y0x1y1):
    """Construct polygon coordinates in numeric list representation from a string list representing a bounding box."""
    minx = int(x0y0x1y1[0])
    miny = int(x0y0x1y1[1])
    maxx = int(x0y0x1y1[2])
    maxy = int(x0y0x1y1[3])
    return [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy]]


def polygon_from_xywh(xywh):
    """Construct polygon coordinates in numeric list representation from numeric dict representing a bounding box."""
    return polygon_from_bbox(*bbox_from_xywh(xywh))


def xywh_from_bbox(minx, miny, maxx, maxy):
    """Convert a bounding box from a numeric list to a numeric dict representation."""
    return {
        'x': minx,
        'y': miny,
        'w': maxx - minx,
        'h': maxy - miny,
    }


def xywh_from_points(points):
    """
    Construct a numeric dict representing a bounding box from polygon coordinates in page representation.
    """
    return xywh_from_bbox(*bbox_from_points(points))


def xywh_from_polygon(polygon):
    """Construct a numeric dict representing a bounding box from polygon coordinates in numeric list representation."""
    return xywh_from_bbox(*bbox_from_polygon(polygon))
