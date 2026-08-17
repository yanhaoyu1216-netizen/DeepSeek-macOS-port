/** 视觉预览菜单只在左键点击菜单外区域时收起。 */
export function shouldDismissPreviewMenu(
  pointerButton: number,
  targetIsInsideMenu: boolean,
): boolean {
  return pointerButton === 0 && !targetIsInsideMenu;
}
