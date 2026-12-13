# SPDX-License-Identifier: GPL-2.0
"""Change the kernel's virtual display (vkms, kernel 7.3) so that it behaves like the display chip of a Raspberry Pi 0 to 3:
it scales pictures (nearest neighbour), has 16 overlay planes, and refuses when the line memory is full. Usage: <folder>"""
import sys
from pathlib import Path

d = Path(sys.argv[1])


def change(name, *pairs):
    p = d / name
    s = p.read_text()
    for old, new in pairs:
        assert s.count(old) == 1, (name, s.count(old), old)
        s = s.replace(old, new)
    p.write_text(s)


change("vkms_drv.h", ("#define NUM_OVERLAY_PLANES 8", "#define NUM_OVERLAY_PLANES 16"),
       ("struct vkms_crtc_state {\n", "struct vkms_crtc_state {\n	int words;\n"))
change("vkms_plane.c", ("""						  DRM_PLANE_NO_SCALING,
						  DRM_PLANE_NO_SCALING,
""", """						  1, INT_MAX,
"""))
change("vkms_composer.c", ("""	drm_rect_fp_to_int(&tmp_src, &current_plane->frame_info->src);
""", """	drm_rect_fp_to_int(&tmp_src, &current_plane->frame_info->src);
	if (drm_rect_width(&tmp_src) != drm_rect_width(&dst_line) ||
	    drm_rect_height(&tmp_src) != drm_rect_height(&current_plane->frame_info->dst)) {
		struct drm_rect *dst = &current_plane->frame_info->dst;
		int sw = drm_rect_width(&tmp_src), dw = drm_rect_width(dst);
		struct pixel_argb_u16 *line = stage_buffer->pixels + crtc_x_limit;

		if (dst->x1 < 0 || dst->x2 > crtc_x_limit || sw > 8192)
			return;
		current_plane->pixel_read_line(current_plane, tmp_src.x1,
			tmp_src.y1 + (y - dst->y1) * drm_rect_height(&tmp_src) / drm_rect_height(dst),
			READ_LEFT_TO_RIGHT, sw, line);
		for (int x = 0; x < dw; x++)
			stage_buffer->pixels[dst->x1 + x] = line[x * sw / dw];
		pre_mul_alpha_blend(stage_buffer, output_buffer, dst->x1, dw);
		return;
	}
"""), ("	stage_buffer.pixels = kvmalloc(line_width * pixel_size, GFP_KERNEL);",
       "	stage_buffer.pixels = kvmalloc((line_width + 8192) * pixel_size, GFP_KERNEL);"))
change("vkms_crtc.c", ("""static int vkms_crtc_atomic_check(struct drm_crtc *crtc,
""", """static int lbm = 48 << 10;
module_param(lbm, int, 0644);
MODULE_PARM_DESC(lbm, "words of line memory for scaled YUV planes, as in __vc4_lbm_size()");

static int vkms_crtc_atomic_check(struct drm_crtc *crtc,
"""), ("	int i = 0, ret;\n", "	int i = 0, ret, words = 0;\n"), ("""		if (!plane_state->visible)
			continue;

		i++;
""", """		if (!plane_state->visible)
			continue;

		if (plane_state->fb->format->is_yuv) {
			u32 w = drm_rect_width(&plane_state->src) >> 16;

			words += roundup((3 * plane_state->crtc_w >= 2 * w ? w : plane_state->crtc_w) * 16, 64) / 2;
		}
		i++;
"""), ("""	vkms_state->active_planes = kzalloc_objs(*vkms_state->active_planes, i);
""", """	/* As in vc4_plane_allocate_lbm(): what is on the screen already keeps its memory. */
	if (words > lbm && words > to_vkms_crtc_state(crtc->state)->words)
		return -ENOSPC;
	vkms_state->words = words;

	vkms_state->active_planes = kzalloc_objs(*vkms_state->active_planes, i);
"""))
