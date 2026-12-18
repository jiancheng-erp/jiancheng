import copy
import datetime
import io
import os
import zipfile
from itertools import groupby
from operator import itemgetter
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

import json

from api_utility import randomIdGenerater
from app_config import db
from shared_apis.batch_info_type import get_order_batch_type_helper
from constants import SHOESIZERANGE
from event_processor import EventProcessor
from file_locations import FILE_STORAGE_PATH, IMAGE_STORAGE_PATH, IMAGE_UPLOAD_PATH
from flask import Blueprint, jsonify, request, send_file, current_app
from general_document.material_statistics import generate_material_statistics_file
from general_document.purchase_divide_order import generate_excel_file
from general_document.size_purchase_divide_order import generate_size_excel_file
from general_document.accessory_purchase_order import (
    generate_accessory_purchase_order,
    split_zipper_orders,
    split_second_purchase_orders,
)
from general_document.hotsole_purchase_order import generate_hotsole_excel_file
from general_document.cutmodel_purchase_divide_order import (
    generate_cut_model_excel_file,
)
from general_document.last_purchase_divide_order import generate_last_excel_file
from general_document.package_purchase_divide_order import generate_package_excel_file
from models import *
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.sql.expression import or_, and_
from sqlalchemy.sql.expression import case

second_purchase_bp = Blueprint("second_purrchase_bp", __name__)

# Material type IDs that stay in standard (fabric/lining/chemical) format
# 1=面料, 2=里料, 4=化工 — these are NOT split by shoe color in the accessory Excel
_ACCESSORY_SPLIT_EXCLUDE_TYPES = {1, 2, 4}

# 库存利用（材料复用）出库类型码，走待审(pending)预占，仓库按订单出库时释放
MATERIAL_REUSE_OUTBOUND_TYPE = 8


def _is_size_fabric(production_instruction_item, material):
    """面料(S)按 material_category 决定：category==1 时为尺码面料（用客人码）。"""
    return (
        production_instruction_item is not None
        and production_instruction_item.material_type == "S"
        and material.material_category == 1
    )


def _is_size_accessory(production_instruction_item, material):
    """辅料(A)按 material_category 决定：category==1 时与烫底/大底一样按码分配（用大底码）。"""
    return material.material_category == 1 and (
        material.material_type_id == 3
        or (
            production_instruction_item is not None
            and production_instruction_item.material_type == "A"
        )
    )


def _is_accessory_item(production_instruction_item, material):
    """辅料(A)或辅料大类材料。"""
    return material.material_type_id == 3 or (
        production_instruction_item is not None
        and production_instruction_item.material_type == "A"
    )


def _is_size_material(production_instruction_item, material):
    """是否走尺码表分支。
    大底/中底/楦头按名称判断，但辅料（如“中底布”）名称含关键字也不能当作底材，
    辅料只由 material_category 决定（_is_size_accessory）；烫底始终按名称判断。
    """
    name = material.material_name or ""
    if "烫底" in name:
        return True
    if not _is_accessory_item(production_instruction_item, material) and any(
        k in name for k in ("大底", "中底", "楦头")
    ):
        return True
    return _is_size_fabric(production_instruction_item, material) or _is_size_accessory(
        production_instruction_item, material
    )


def _split_size_accessory_by_shoe_color(purchase_order, purchase_order_item, bom_item):
    """分码辅料按鞋型颜色拆分采购码数。
    在同一二次 BOM 下查找该辅料(material/model/spec/color 一致)的所有鞋型颜色 BOM 行，
    每个码按各颜色 BOM 用量占比分摊采购量（最大余数法保证总数不变）。
    返回 [(shoe_color_name, {actual_size: amount}), ...]；仅一种颜色时直接返回采购项原码数。
    """
    def _own_amounts():
        return {
            size: getattr(purchase_order_item, f"size_{size}_purchase_amount", 0) or 0
            for size in SHOESIZERANGE
        }

    material_id = bom_item.material_id if bom_item else purchase_order_item.material_id
    q = (
        db.session.query(BomItem, Color)
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
        .join(ShoeType, ShoeType.shoe_type_id == OrderShoeType.shoe_type_id)
        .join(Color, Color.color_id == ShoeType.color_id)
        .filter(
            Bom.total_bom_id == purchase_order.bom_id,
            BomItem.material_id == material_id,
        )
    )
    if purchase_order_item.material_model:
        q = q.filter(BomItem.material_model == purchase_order_item.material_model)
    if purchase_order_item.material_specification:
        q = q.filter(
            BomItem.material_specification == purchase_order_item.material_specification
        )
    if purchase_order_item.color:
        q = q.filter(BomItem.bom_item_color == purchase_order_item.color)

    groups = {}
    for bi, color in q.order_by(Color.color_id, BomItem.bom_item_id).all():
        usage = groups.setdefault(
            color.color_id, {"name": color.color_name or "", "usage": {}}
        )["usage"]
        for size in SHOESIZERANGE:
            usage[size] = usage.get(size, Decimal(0)) + Decimal(
                str(getattr(bi, f"size_{size}_total_usage", 0) or 0)
            )
    group_list = list(groups.values())
    if len(group_list) <= 1:
        return [(group_list[0]["name"] if group_list else "", _own_amounts())]

    result = [(g["name"], {}) for g in group_list]
    for size in SHOESIZERANGE:
        total = Decimal(str(getattr(purchase_order_item, f"size_{size}_purchase_amount", 0) or 0))
        weights = [g["usage"].get(size, Decimal(0)) for g in group_list]
        weight_sum = sum(weights)
        if weight_sum <= 0:
            allocated = [total] + [Decimal(0)] * (len(group_list) - 1)
        else:
            raw = [total * w / weight_sum for w in weights]
            allocated = [r.to_integral_value(rounding=ROUND_DOWN) for r in raw]
            leftover = total - sum(allocated)
            order = sorted(
                range(len(raw)), key=lambda i: raw[i] - allocated[i], reverse=True
            )
            for i in order:
                if leftover < 1:
                    break
                allocated[i] += 1
                leftover -= 1
            allocated[0] += leftover
        for (_, amounts), value in zip(result, allocated):
            amounts[size] = int(value) if value == value.to_integral_value() else float(value)
    return result


def _build_size_accessory_rows(
    purchase_order,
    purchase_order_item,
    bom_item,
    material,
    order_shoe_rid,
    size_values,
    order_size_table,
    customer_size_map,
):
    """分码辅料采购单行：型号列=工厂型号+鞋型颜色，类别列=材料名称+型号+规格+颜色。"""
    item_full_name = " ".join(
        part
        for part in (
            material.material_name,
            bom_item.material_model if bom_item else purchase_order_item.material_model,
            bom_item.material_specification if bom_item else purchase_order_item.material_specification,
            bom_item.bom_item_color if bom_item else purchase_order_item.color,
        )
        if part
    )
    remark = bom_item.remark if bom_item else purchase_order_item.remark
    rows = []
    for shoe_color_name, amounts in _split_size_accessory_by_shoe_color(
        purchase_order, purchase_order_item, bom_item
    ):
        obj = {
            "物品名称": item_full_name,
            "型号": f"{order_shoe_rid}{shoe_color_name}",
            "类别": item_full_name,
            "备注": remark,
        }
        for index, size_value in enumerate(size_values):
            customer_value = order_size_table["客人码"][index]
            if customer_value in customer_size_map:
                obj[size_value] = amounts.get(customer_size_map[customer_value], 0)
        rows.append(obj)
    return rows


def _reserve_material_reuse_outbound(order_id, order_shoe_id, warehouse_usage_info, remark=""):
    """为库存利用创建一条待审(status=0)材料复用出库单(type=8)，占用 pending_outbound。

    仅数量类材料调用。每条 warehouseUsageInfo 会被回写 outboundRecordId /
    outboundRecordDetailId，供后续编辑撤销与仓库释放精准定位。不改动 current_amount。
    返回更新后的 warehouseUsageInfo。
    """
    if not warehouse_usage_info:
        return warehouse_usage_info
    now = datetime.datetime.now()
    outbound_record = OutboundRecord(
        outbound_rid="OR" + now.strftime("%Y%m%d%H%M%S") + "T" + str(MATERIAL_REUSE_OUTBOUND_TYPE),
        outbound_datetime=now,
        outbound_type=MATERIAL_REUSE_OUTBOUND_TYPE,
        approval_status=0,
        is_sized_material=0,
        remark=remark,
    )
    db.session.add(outbound_record)
    db.session.flush()
    for storage_line in warehouse_usage_info:
        storage_id = storage_line["materialStorageId"]
        use_amount = Decimal(str(storage_line["useAmount"]))
        material_storage = (
            db.session.query(MaterialStorage)
            .filter(MaterialStorage.material_storage_id == storage_id)
            .first()
        )
        if not material_storage:
            continue
        average_price = material_storage.average_price or 0
        detail = OutboundRecordDetail(
            outbound_record_id=outbound_record.outbound_record_id,
            outbound_amount=use_amount,
            unit_price=average_price,
            item_total_price=use_amount * Decimal(str(average_price)),
            material_storage_id=storage_id,
            spu_material_id=material_storage.spu_material_id,
            order_id=order_id,
            order_shoe_id=order_shoe_id,
        )
        db.session.add(detail)
        db.session.flush()
        material_storage.pending_outbound = (material_storage.pending_outbound or 0) + use_amount
        storage_line["outboundRecordId"] = outbound_record.outbound_record_id
        storage_line["outboundRecordDetailId"] = detail.id
    return warehouse_usage_info


def _release_material_reuse_reservation(warehouse_usage_info):
    """撤销库存利用的待审出库预占（编辑二采或删除时）。

    仅对仍处于待审(status=0)的记录生效；若已被仓库释放/审核则不再回退，交由退回流程处理。
    兼容旧数据：没有 outboundRecordDetailId 的按旧逻辑回加 current_amount。
    """
    if not warehouse_usage_info:
        return
    touched_records = set()
    for storage_line in warehouse_usage_info:
        detail_id = storage_line.get("outboundRecordDetailId")
        if detail_id:
            detail = (
                db.session.query(OutboundRecordDetail)
                .filter(OutboundRecordDetail.id == detail_id)
                .first()
            )
            if not detail:
                continue
            record = (
                db.session.query(OutboundRecord)
                .filter(OutboundRecord.outbound_record_id == detail.outbound_record_id)
                .first()
            )
            if record and record.approval_status == 0:
                material_storage = (
                    db.session.query(MaterialStorage)
                    .filter(MaterialStorage.material_storage_id == detail.material_storage_id)
                    .first()
                )
                if material_storage:
                    material_storage.pending_outbound = (
                        material_storage.pending_outbound or 0
                    ) - (detail.outbound_amount or 0)
                touched_records.add(detail.outbound_record_id)
                db.session.delete(detail)
            continue
        # 旧数据兼容：无出库明细关联，直接回加库存
        storage_id = storage_line.get("materialStorageId")
        use_amount = Decimal(str(storage_line.get("useAmount", 0)))
        if storage_id:
            material_storage = (
                db.session.query(MaterialStorage)
                .filter(MaterialStorage.material_storage_id == storage_id)
                .first()
            )
            if material_storage:
                material_storage.current_amount = (
                    material_storage.current_amount or 0
                ) + use_amount
    db.session.flush()
    for record_id in touched_records:
        remaining = (
            db.session.query(OutboundRecordDetail)
            .filter(OutboundRecordDetail.outbound_record_id == record_id)
            .count()
        )
        if remaining == 0:
            db.session.query(OutboundRecord).filter(
                OutboundRecord.outbound_record_id == record_id
            ).delete()


def _split_crafts(craft_name):
    return [c.strip() for c in (craft_name or "").split("@") if c and c.strip()]


def _resolve_hotsole_crafts(hotsole_bis):
    """返回 {bom_item_id: 工艺说明}，烫底采购订单生成时以投产指令单最新工艺(pre_craft_name)为准。

    二次BOM 会把「a@b」形式的多工艺拆成多条 BomItem（每条一个工艺，共用同一
    production_instruction_item_id），且 BOM 中的 craft_name 可能是工艺被修改（退回）
    前的陈旧值。因此按 (bom_id, 指令单明细) 分组：
    - 行的 craft_name 仍在最新工艺列表中：保留该行自己的工艺（不能把完整工艺串写到每一行）；
    - 行的 craft_name 已陈旧：依次分配尚未被其它行占用的最新工艺；
    - 只有一行：直接使用最新工艺全串；
    - 无关联指令单或指令单工艺为空：回退到 BOM 工艺名。
    """
    pii_ids = {
        bi.production_instruction_item_id
        for bi in hotsole_bis
        if bi.production_instruction_item_id is not None
    }
    latest_by_pii = {}
    if pii_ids:
        for pii_id, pre_craft in (
            db.session.query(
                ProductionInstructionItem.production_instruction_item_id,
                ProductionInstructionItem.pre_craft_name,
            )
            .filter(ProductionInstructionItem.production_instruction_item_id.in_(pii_ids))
            .all()
        ):
            latest = _split_crafts(pre_craft)
            if latest:
                latest_by_pii[pii_id] = latest

    groups = {}
    for bi in sorted(hotsole_bis, key=lambda x: x.bom_item_id):
        groups.setdefault((bi.bom_id, bi.production_instruction_item_id), []).append(bi)

    result = {}
    for (_, pii_id), rows in groups.items():
        latest = latest_by_pii.get(pii_id)
        if not latest:
            for bi in rows:
                result[bi.bom_item_id] = bi.craft_name
            continue
        if len(rows) == 1:
            result[rows[0].bom_item_id] = "@".join(latest)
            continue
        unused = list(latest)
        pending = []
        for bi in rows:
            own = (bi.craft_name or "").strip()
            if own in unused:
                unused.remove(own)
                result[bi.bom_item_id] = own
            else:
                pending.append(bi)
        for bi in pending:
            result[bi.bom_item_id] = unused.pop(0) if unused else "@".join(latest)
    return result


def _attach_first_purchase_hotsole_refs(items, total_bom_id):
    """把一次采购负责的烫底类材料（H 类、非「烫底」本身）作为参考信息挂到
    总仓采购的「烫底」条目上（firstPurchaseHotsole），仅供查看，不单独成行、不参与保存。"""
    entities = (
        db.session.query(
            BomItem,
            Material,
            Supplier,
            PurchaseOrderItem,
            ProductionInstructionItem,
        )
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(Material, Material.material_id == BomItem.material_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .join(
            ProductionInstructionItem,
            ProductionInstructionItem.production_instruction_item_id
            == BomItem.production_instruction_item_id,
        )
        .outerjoin(
            PurchaseOrderItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id
        )
        .filter(
            Bom.total_bom_id == total_bom_id,
            ProductionInstructionItem.material_type == "H",
            Material.material_name != "烫底",
        )
        .order_by(Supplier.supplier_name, Material.material_name)
        .all()
    )

    refs = {}
    for bom_item, material, supplier, purchase_order_item, pii in entities:
        key = (
            supplier.supplier_name,
            material.material_name,
            bom_item.material_model,
            bom_item.material_specification,
            bom_item.bom_item_color or "",
        )
        purchase_amount = (
            purchase_order_item.purchase_amount
            if purchase_order_item and purchase_order_item.purchase_amount is not None
            else Decimal(0.00)
        )
        if key not in refs:
            refs[key] = {
                "supplierName": supplier.supplier_name,
                "materialName": material.material_name,
                "materialModel": bom_item.material_model,
                "materialSpecification": bom_item.material_specification,
                "color": bom_item.bom_item_color,
                "unit": material.material_unit,
                "craftName": pii.pre_craft_name or bom_item.craft_name,
                "approvalUsage": bom_item.total_usage or Decimal(0.00),
                "purchaseAmount": purchase_amount,
            }
        else:
            refs[key]["approvalUsage"] += bom_item.total_usage or Decimal(0.00)
            refs[key]["purchaseAmount"] += purchase_amount

    if not refs:
        return
    ref_list = list(refs.values())
    for item in items:
        if "烫底" in (item.get("materialName") or ""):
            item["firstPurchaseHotsole"] = ref_list


def _get_shoe_color_rank(order_shoe_id):
    """鞋型颜色顺序：按该订单鞋款下鞋型（order_shoe_type）录入顺序，返回 {颜色名: 序号}。"""
    rows = (
        db.session.query(Color.color_name)
        .join(ShoeType, ShoeType.color_id == Color.color_id)
        .join(OrderShoeType, OrderShoeType.shoe_type_id == ShoeType.shoe_type_id)
        .filter(OrderShoeType.order_shoe_id == order_shoe_id)
        .order_by(OrderShoeType.order_shoe_type_id)
        .all()
    )
    rank = {}
    for (color_name,) in rows:
        rank.setdefault(color_name or "", len(rank))
    return rank


def _split_accessory_by_shoe_color(total_bom_id, material_id, purchase_amount):
    """Legacy wrapper — no longer used for new downloads. Kept for compatibility."""
    color_rows = (
        db.session.query(BomItem, Color)
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
        .join(ShoeType, OrderShoeType.shoe_type_id == ShoeType.shoe_type_id)
        .join(Color, ShoeType.color_id == Color.color_id)
        .filter(
            Bom.total_bom_id == total_bom_id,
            BomItem.material_id == material_id,
        )
        .all()
    )
    if not color_rows or len(color_rows) <= 1:
        shoe_color = color_rows[0].Color.color_name if color_rows else None
        return [(shoe_color, purchase_amount)]
    total_usage = sum(
        Decimal(str(r.BomItem.total_usage)) if r.BomItem.total_usage else Decimal(0)
        for r in color_rows
    )
    if total_usage == 0:
        return [(r.Color.color_name, purchase_amount) for r in color_rows[:1]]
    results = []
    purchase_dec = Decimal(str(purchase_amount))
    for r in color_rows:
        usage = Decimal(str(r.BomItem.total_usage)) if r.BomItem.total_usage else Decimal(0)
        proportion = usage / total_usage
        color_amount = (purchase_dec * proportion).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        results.append((r.Color.color_name, color_amount))
    return results


def _split_accessory_by_order_shoe(
    order_shoe_id, purchase_order_item, source_bom_item, split_by_pair=False
):
    """
    按面色拆分辅料采购量。
    直接用 POI 自身的 material_id/model/spec/color 查询该订单鞋款所有配色下的 BOM 条目，
    不依赖 source_bom_item 的 bom_item_id（避免老 BOM 条目 zipper_pair_id=NULL 的干扰）。
    split_by_pair=False：同色取 zipper_pair_id 最大非 NULL 的行（优先已配对行）。
    split_by_pair=True（鞋眼）：按 (鞋型颜色, 配对组) 分组，使配对鞋眼与单独鞋眼
    各自成行，按用量占比分摊采购量。
    返回 [(shoe_color_name, amount, zipper_pair_id, row_key), ...]
    row_key（非鞋眼时为 bom_item_id）用于让完全相同的重复 BOM 行在 Excel 合并阶段保持分行。
    """
    material_id = purchase_order_item.material_id
    material_model = purchase_order_item.material_model
    material_specification = purchase_order_item.material_specification
    bom_item_color = purchase_order_item.color

    # zipper_pair_id 可能存于 bom_item，也可能仅存于关联的 production_instruction_item
    # （配对组对话框可针对不同 docType 设置），故 COALESCE 两者
    pair_id_expr = db.func.coalesce(
        BomItem.zipper_pair_id, ProductionInstructionItem.zipper_pair_id
    ).label("pair_id")
    q = (
        db.session.query(BomItem, Color, pair_id_expr)
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
        .join(ShoeType, OrderShoeType.shoe_type_id == ShoeType.shoe_type_id)
        .join(Color, ShoeType.color_id == Color.color_id)
        .outerjoin(
            ProductionInstructionItem,
            BomItem.production_instruction_item_id
            == ProductionInstructionItem.production_instruction_item_id,
        )
        .filter(
            OrderShoeType.order_shoe_id == order_shoe_id,
            BomItem.material_id == material_id,
        )
    )
    if material_model:
        q = q.filter(BomItem.material_model == material_model)
    if material_specification:
        q = q.filter(BomItem.material_specification == material_specification)
    if bom_item_color:
        q = q.filter(BomItem.bom_item_color == bom_item_color)

    color_rows = q.all()

    # 归组：
    #  - 鞋眼(split_by_pair=True)：按 (鞋型颜色, 配对组) 分组，使配对鞋眼(+垫片)与
    #    单独鞋眼分别成行
    #  - 其它辅料(split_by_pair=False)：每个 BOM 行各自成行，技术部填写的完全相同的
    #    重复辅料行在采购 Excel 中保持分行（不按鞋型颜色去重）
    # bucket 结构：[shoe_color_name, pair_id, usage, row_key]
    # row_key 用于让「完全相同的重复 BOM 行」在采购 Excel 合并阶段保持分行（取 bom_item_id）
    if split_by_pair:
        grouped: dict = {}
        for r in color_rows:
            key = (r.Color.color_id, r.pair_id)
            usage = Decimal(str(r.BomItem.total_usage)) if r.BomItem.total_usage else Decimal(0)
            if key not in grouped:
                grouped[key] = [r.Color.color_name, r.pair_id, usage, None]
            else:
                grouped[key][2] += usage
        buckets = list(grouped.values())
    else:
        buckets = [
            [
                r.Color.color_name,
                r.pair_id,
                Decimal(str(r.BomItem.total_usage)) if r.BomItem.total_usage else Decimal(0),
                r.BomItem.bom_item_id,
            ]
            for r in sorted(
                color_rows,
                key=lambda x: (x.Color.color_name or "", x.BomItem.bom_item_id),
            )
        ]

    if not buckets:
        return [("", purchase_order_item.purchase_amount, None, None)]
    if len(buckets) == 1:
        b = buckets[0]
        return [(b[0], purchase_order_item.purchase_amount, b[1], b[3])]

    total_usage = sum(b[2] for b in buckets)
    if total_usage == 0:
        b = buckets[0]
        return [(b[0], purchase_order_item.purchase_amount, b[1], b[3])]
    results = []
    purchase_dec = Decimal(str(purchase_order_item.purchase_amount))
    for b in buckets:
        proportion = b[2] / total_usage
        color_amount = (purchase_dec * proportion).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        results.append((b[0], color_amount, b[1], b[3]))
    return results

material_order = case(
    (ProductionInstructionItem.material_type == "S", 1),
    (ProductionInstructionItem.material_type == "I", 2),
    (ProductionInstructionItem.material_type == "O", 3),
    (ProductionInstructionItem.material_type == "M", 4),
    (ProductionInstructionItem.material_type == "H", 5),
    else_=6,  # Default for any other values (if any)
)


@second_purchase_bp.route("/secondpurchase/getordershoelist", methods=["GET"])
def get_order_shoe_list():
    order_id = request.args.get("orderid")

    # Querying the necessary data with joins and filters
    entities = (
        db.session.query(
            Order,
            OrderShoe,
            OrderShoeType,
            Shoe,
            ShoeType,
            Color,
            Bom,
            TotalBom,
            PurchaseOrder,
        )
        .join(OrderShoe, Order.order_id == OrderShoe.order_id)
        .join(OrderShoeType, OrderShoe.order_shoe_id == OrderShoeType.order_shoe_id)
        .join(ShoeType, ShoeType.shoe_type_id == OrderShoeType.shoe_type_id)
        .join(Shoe, Shoe.shoe_id == ShoeType.shoe_id)
        .join(Color, ShoeType.color_id == Color.color_id)
        .outerjoin(TotalBom, OrderShoe.order_shoe_id == TotalBom.order_shoe_id)
        .outerjoin(
            Bom, OrderShoeType.order_shoe_type_id == Bom.order_shoe_type_id
        )  # Assuming BOM is optional
        .outerjoin(
            PurchaseOrder,
            (
                (PurchaseOrder.bom_id == TotalBom.total_bom_id)
                & (PurchaseOrder.purchase_order_type == "S")
            ),
        )
        .filter(Order.order_id == order_id)
        .filter(TotalBom.total_bom_rid.like("%TF"))
        .all()
    )

    # Initialize the result list
    result_dict = {}

    # Loop through the entities to build the result
    for entity in entities:
        (
            order,
            order_shoe,
            order_shoe_type,
            shoe,
            shoe_type,
            color,
            bom,
            total_bom,
            purchase_order,
        ) = entity
        status_string = ""
        statuses = (
            db.session.query(OrderShoeStatus, OrderShoeStatusReference)
            .join(
                OrderShoeStatusReference,
                OrderShoeStatus.current_status == OrderShoeStatusReference.status_id,
            )
            .filter(OrderShoeStatus.order_shoe_id == order_shoe.order_shoe_id)
            .all()
        )
        for status in statuses:
            status_string = (
                status_string + status.OrderShoeStatusReference.status_name + " "
            )
        if purchase_order:
            if purchase_order.purchase_order_status == "1":
                current_status = "已保存"
            elif purchase_order.purchase_order_status == "2":
                current_status = "已提交"
            else:
                return jsonify({"message": "采购单状态错误"}), 400
        else:
            current_status = "未填写"
        # Grouping by shoe_rid (inheritId) to avoid duplicate shoes
        # Initialize the result dictionary for the shoe if not already present
        if shoe.shoe_rid not in result_dict:
            result_dict[shoe.shoe_rid] = {
                "orderId": order.order_rid,
                "orderShoeId": order_shoe.order_shoe_id,
                "inheritId": shoe.shoe_rid,
                "currentStatus": current_status,
                "totalBomId": total_bom.total_bom_rid if total_bom else "未填写",
                "purchaseOrderId": (
                    purchase_order.purchase_order_rid if purchase_order else "未填写"
                ),
                "status": status_string,
                "customerId": order_shoe.customer_product_name,
                "designer": shoe.shoe_designer,
                "editter": order_shoe.adjust_staff,
                "typeInfos": [],  # Initialize list for type info (colors, etc.)
                "colorSet": set(),  # Initialize set to track colors and prevent duplicate entries
            }

        # Check if this color already exists in typeInfos
        existing_entry = next(
            (
                info
                for info in result_dict[shoe.shoe_rid]["typeInfos"]
                if info["color"] == color.color_name
            ),
            None,
        )

        # Prepare BOM and PurchaseOrder details
        first_bom_id = None
        first_bom_status = "未填写"
        first_purchase_order_id = None
        first_purchase_order_status = "未填写"
        second_bom_id = None
        second_bom_db_id = None
        second_bom_status = "未填写"
        second_purchase_order_id = None
        second_purchase_order_status = "未填写"

        # Set BOM details based on bom_type
        if bom:
            if bom.bom_type == 0:
                first_bom_id = bom.bom_rid
                first_bom_status = {
                    "1": "材料已保存",
                    "2": "材料已提交",
                    "3": "等待用量填写",
                    "4": "用量填写已保存",
                    "5": "用量填写已提交",
                    "6": "用量填写已下发",
                }.get(bom.bom_status, "未填写")
            elif bom.bom_type == 1:
                second_bom_id = bom.bom_rid
                second_bom_db_id = bom.bom_id
                second_bom_status = {"1": "已保存", "2": "已提交", "3": "已下发"}.get(
                    bom.bom_status, "未填写"
                )

        # Set PurchaseOrder details based on purchase_order_type
        if purchase_order:
            if purchase_order.purchase_order_type == "F":
                first_purchase_order_id = purchase_order.purchase_order_rid
                first_purchase_order_status = {
                    "1": "已保存",
                    "2": "已提交",
                    "3": "已下发",
                }.get(purchase_order.purchase_order_status, "未填写")
            elif purchase_order.purchase_order_type == "S":
                second_purchase_order_id = purchase_order.purchase_order_rid
                second_purchase_order_status = {
                    "1": "已保存",
                    "2": "已提交",
                    "3": "已下发",
                }.get(purchase_order.purchase_order_status, "未填写")

        # If the color entry already exists, update it with BOM details
        if existing_entry:
            # Update only if fields are not already filled to prevent overwriting
            if first_bom_id and existing_entry.get("firstBomId") == "未填写":
                existing_entry["firstBomId"] = first_bom_id
                existing_entry["firstBomStatus"] = first_bom_status
            if (
                first_purchase_order_id
                and existing_entry.get("firstPurchaseOrderId") == "未填写"
            ):
                existing_entry["firstPurchaseOrderId"] = first_purchase_order_id
                existing_entry["firstPurchaseOrderStatus"] = first_purchase_order_status

            if second_bom_db_id and not existing_entry.get("secondBomDbId"):
                existing_entry["secondBomId"] = second_bom_id if second_bom_id else "未填写"
                existing_entry["secondBomDbId"] = second_bom_db_id
                existing_entry["secondBomStatus"] = second_bom_status
            if (
                second_purchase_order_id
                and existing_entry.get("secondPurchaseOrderId") == "未填写"
            ):
                existing_entry["secondPurchaseOrderId"] = second_purchase_order_id
                existing_entry["secondPurchaseOrderStatus"] = (
                    second_purchase_order_status
                )
        else:
            # If the color doesn't exist, create a new entry in typeInfos
            result_dict[shoe.shoe_rid]["typeInfos"].append(
                {
                    "orderShoeTypeId": order_shoe_type.order_shoe_type_id,
                    "orderShoeRid": shoe.shoe_rid,
                    "color": color.color_name,
                    "image": (
                        IMAGE_STORAGE_PATH + shoe_type.shoe_image_url
                        if shoe_type.shoe_image_url
                        else None
                    ),
                    "firstBomId": first_bom_id if first_bom_id else "未填写",
                    "firstBomStatus": first_bom_status,
                    "firstPurchaseOrderId": (
                        first_purchase_order_id if first_purchase_order_id else "未填写"
                    ),
                    "firstPurchaseOrderStatus": first_purchase_order_status,
                    "secondBomId": second_bom_id if second_bom_id else "未填写",
                    "secondBomDbId": second_bom_db_id,
                    "secondBomStatus": second_bom_status,
                    "secondPurchaseOrderId": (
                        second_purchase_order_id
                        if second_purchase_order_id
                        else "未填写"
                    ),
                    "secondPurchaseOrderStatus": second_purchase_order_status,
                }
            )

        # Add the color to colorSet to prevent future duplicates
        result_dict[shoe.shoe_rid]["colorSet"].add(color.color_name)

    # Remove the colorSet before returning the result
    for shoe_rid in result_dict:
        result_dict[shoe_rid].pop("colorSet")

    # Convert result_dict to a list of values
    result = list(result_dict.values())

    return jsonify(result)


@second_purchase_bp.route("/secondpurchase/getnewpurchaseorderid", methods=["GET"])
def get_new_purchase_order_id():
    department_id = "01"
    current_time_stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")[:-5]
    random_string = randomIdGenerater(6)
    purchase_order_id = department_id + current_time_stamp + random_string + "S"
    return jsonify({"purchaseOrderId": purchase_order_id})


@second_purchase_bp.route("/secondpurchase/getshoebomitems", methods=["GET"])
def get_shoe_bom_items():
    bom_rid = request.args.get("bomrid")
    order_id = request.args.get("orderid")
    # get shoe size names
    size_name_info = get_order_batch_type_helper(order_id)
    material_order = case(
        (ProductionInstructionItem.material_type == "S", 1),
        (ProductionInstructionItem.material_type == "I", 2),
        (ProductionInstructionItem.material_type == "O", 3),
        (ProductionInstructionItem.material_type == "M", 4),
        (ProductionInstructionItem.material_type == "H", 5),
        else_=6,  # Default for any other values (if any)
    )
    # Query all Bom items under the given TotalBom, based on the bom_rid
    entities = (
        db.session.query(
            BomItem,
            Material,
            MaterialType,
            Supplier,
            PurchaseOrderItem,
            ProductionInstructionItem,
        )
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(TotalBom, Bom.total_bom_id == TotalBom.total_bom_id)
        .join(Material, Material.material_id == BomItem.material_id)
        .join(MaterialType, MaterialType.material_type_id == Material.material_type_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .outerjoin(
            PurchaseOrderItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id
        )
        .outerjoin(
            ProductionInstructionItem,
            ProductionInstructionItem.production_instruction_item_id
            == BomItem.production_instruction_item_id,
        )
        .filter(
            TotalBom.total_bom_rid == bom_rid,
            or_(
                ProductionInstructionItem.material_type == "A",
                Material.material_type_id == 3,
                and_(
                    ProductionInstructionItem.material_type == "H",
                    Material.material_name == "烫底"
                )
            )
        )
        .order_by(material_order, Supplier.supplier_name, Material.material_name)
        .all()
    )

    # Dictionary to combine duplicated items
    combined_items = {}

    for entity in entities:
        (
            bom_item,
            material,
            material_type,
            supplier,
            purchase_order_item,
            production_instruction_item,
        ) = entity

        # Create a unique key for each item based on essential attributes
        key = (
            material_type.material_type_name,
            material.material_name,
            bom_item.material_model,
            bom_item.material_specification,
            bom_item.bom_item_color if bom_item.bom_item_color else "",
            supplier.supplier_name,
        )

        # Initialize sizeInfo structure for this item
        size_info_template = {
            f"{name_obj['label']}": {"approvalAmount": Decimal(0.00), "purchaseAmount": Decimal(0.00)}
            for name_obj in size_name_info
        }
        inbound_material_id = (
            purchase_order_item.inbound_material_id
            if purchase_order_item
            else material.material_id
        )
        if inbound_material_id is None:
            inbound_material_id = material.material_id
        inbound_material_obj = (
            db.session.query(Material)
            .filter(Material.material_id == inbound_material_id)
            .first()
        )
        inbound_material_name = (
            inbound_material_obj.material_name
            if inbound_material_obj
            else material.material_name
        )
        # If key already exists, accumulate the data; otherwise, initialize
        if key not in combined_items:
            combined_items[key] = {
                "bomItemId": bom_item.bom_item_id,
                "purchaseOrderItemId": (
                    purchase_order_item.purchase_order_item_id
                    if purchase_order_item
                    else None
                ),
                "materialTypeId": material.material_type_id,
                "materialType": material_type.material_type_name,
                "materialProductionInstructionType": production_instruction_item.material_type if production_instruction_item else None,
                "materialId": material.material_id,
                "inboundMaterialId": inbound_material_id,
                "inboundUnit": (
                    purchase_order_item.inbound_unit
                    if purchase_order_item
                    else material.material_unit
                ),
                "materialName": material.material_name,
                "inboundMaterialName": inbound_material_name,
                "craftName": (
                    production_instruction_item.pre_craft_name
                    if production_instruction_item
                    and production_instruction_item.pre_craft_name
                    else bom_item.craft_name
                ),
                "materialModel": (
                    purchase_order_item.material_model
                    if purchase_order_item
                    else bom_item.material_model
                ),
                "materialSpecification": (
                    purchase_order_item.material_specification
                    if purchase_order_item
                    else bom_item.material_specification
                ),
                "color": (
                    purchase_order_item.color
                    if purchase_order_item
                    else bom_item.bom_item_color
                ),
                "unit": material.material_unit,
                "unitUsage": bom_item.unit_usage
                or (Decimal(0.00) if material.material_category == 0 else None),
                "approvalUsage": bom_item.total_usage or Decimal(0.00),
                "useDepart": bom_item.department_id,
                "purchaseAmount": (
                    purchase_order_item.purchase_amount
                    if purchase_order_item
                    else bom_item.total_usage
                ),
                "supplierId": supplier.supplier_id,
                "supplierName": supplier.supplier_name,
                "materialCategory": material.material_category,
                "remark": (
                    purchase_order_item.remark
                    if purchase_order_item
                    else bom_item.remark
                ),
                "sizeInfo": copy.deepcopy(
                    size_info_template
                ),  # Deep copy to ensure independence
                "warehouseUsageInfo": (
                    json.loads(purchase_order_item.related_selected_material_storage)
                    if purchase_order_item
                    and purchase_order_item.related_selected_material_storage
                    else []
                ),
            }
        else:
            if combined_items[key]["purchaseOrderItemId"] is None:
                combined_items[key]["purchaseOrderItemId"] = (
                    purchase_order_item.purchase_order_item_id
                    if purchase_order_item
                    else None
                )
                combined_items[key]["bomItemId"] = (
                    bom_item.bom_item_id
                    if purchase_order_item
                    else combined_items[key]["bomItemId"]
                )
            combined_items[key]["approvalUsage"] += (
                bom_item.total_usage if bom_item.total_usage else Decimal(0.00)
            )
            combined_items[key]["purchaseAmount"] += (
                purchase_order_item.purchase_amount
                if purchase_order_item
                else bom_item.total_usage
            )

        # Accumulate data for each size in sizeInfo
        for i in range(len(size_name_info)):
            db_name = i + 34
            size_field = f"size_{db_name}_total_usage"
            purchase_field = f"size_{db_name}_purchase_amount"

            approval_amount = getattr(bom_item, size_field, Decimal(0.00)) or Decimal(0.00)
            purchase_amount = (
                getattr(purchase_order_item, purchase_field, Decimal(0.00))
                if purchase_order_item
                else Decimal(0.00)
            )
            approval_amount = approval_amount if approval_amount is not None else Decimal(0.00)
            purchase_amount = purchase_amount if purchase_amount is not None else Decimal(0.00)

            combined_items[key]["sizeInfo"][f"{size_name_info[i]['label']}"][
                "approvalAmount"
            ] += approval_amount
            combined_items[key]["sizeInfo"][f"{size_name_info[i]['label']}"][
                "purchaseAmount"
            ] += purchase_amount

    # Format result for JSON response
    result = [
        {
            **value,
            "sizeInfo": [
                {
                    "size": size,
                    "approvalAmount": info["approvalAmount"],
                    "purchaseAmount": info["purchaseAmount"],
                }
                for size, info in value["sizeInfo"].items()
            ],
        }
        for value in combined_items.values()
    ]

    total_bom = (
        db.session.query(TotalBom).filter(TotalBom.total_bom_rid == bom_rid).first()
    )
    if total_bom:
        _attach_first_purchase_hotsole_refs(result, total_bom.total_bom_id)

    return jsonify(result)


@second_purchase_bp.route("/secondpurchase/getpurchaseitemsforedit", methods=["GET"])
def get_purchase_items_for_edit():
    """编辑已保存的二次采购订单时，直接读取已保存的采购项（与预览同源），
    逐条返回，保证编辑与预览一致。首次生成仍走 get_shoe_bom_items（从 BOM 派生）。"""
    purchase_order_id = request.args.get("purchaseOrderId")
    order_id = request.args.get("orderid")
    size_name_info = get_order_batch_type_helper(order_id)

    query = (
        db.session.query(
            PurchaseOrderItem,
            BomItem,
            ProductionInstructionItem,
            Material,
            MaterialType,
            Supplier,
        )
        .join(
            PurchaseDivideOrder,
            PurchaseDivideOrder.purchase_divide_order_id
            == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .outerjoin(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .outerjoin(
            ProductionInstructionItem,
            BomItem.production_instruction_item_id
            == ProductionInstructionItem.production_instruction_item_id,
        )
        .join(
            Material,
            Material.material_id
            == db.func.coalesce(
                PurchaseOrderItem.inbound_material_id,
                PurchaseOrderItem.material_id,
            ),
        )
        .join(MaterialType, Material.material_type_id == MaterialType.material_type_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .order_by(material_order, Supplier.supplier_name, Material.material_name)
        .all()
    )

    result = []
    for (
        purchase_order_item,
        bom_item,
        production_instruction_item,
        material,
        material_type,
        supplier,
    ) in query:
        size_info = []
        for i in range(len(size_name_info)):
            db_name = i + 34
            approval_amount = (
                getattr(bom_item, f"size_{db_name}_total_usage", Decimal(0.00))
                if bom_item
                else Decimal(0.00)
            ) or Decimal(0.00)
            purchase_amount = (
                getattr(purchase_order_item, f"size_{db_name}_purchase_amount", Decimal(0.00))
                or Decimal(0.00)
            )
            size_info.append(
                {
                    "size": size_name_info[i]["label"],
                    "approvalAmount": approval_amount,
                    "purchaseAmount": purchase_amount,
                }
            )

        result.append(
            {
                "bomItemId": purchase_order_item.bom_item_id,
                "purchaseOrderItemId": purchase_order_item.purchase_order_item_id,
                "materialTypeId": material.material_type_id,
                "materialType": material_type.material_type_name,
                "materialProductionInstructionType": (
                    production_instruction_item.material_type
                    if production_instruction_item
                    else None
                ),
                "materialId": purchase_order_item.material_id,
                "inboundMaterialId": purchase_order_item.inbound_material_id
                or purchase_order_item.material_id,
                "inboundUnit": purchase_order_item.inbound_unit or material.material_unit,
                "materialName": material.material_name,
                "inboundMaterialName": material.material_name,
                "craftName": (
                    production_instruction_item.pre_craft_name
                    if production_instruction_item
                    and production_instruction_item.pre_craft_name
                    else purchase_order_item.craft_name
                ),
                "materialModel": purchase_order_item.material_model,
                "materialSpecification": purchase_order_item.material_specification,
                "color": purchase_order_item.color,
                "unit": material.material_unit,
                "unitUsage": bom_item.unit_usage
                if bom_item
                and (bom_item.unit_usage is not None or material.material_category != 0)
                else (Decimal(0.00) if material.material_category == 0 else None),
                "approvalUsage": (
                    purchase_order_item.approval_amount
                    if purchase_order_item.approval_amount is not None
                    else (bom_item.total_usage if bom_item else Decimal(0.00))
                ),
                "useDepart": bom_item.department_id if bom_item else None,
                "purchaseAmount": purchase_order_item.purchase_amount,
                "supplierId": supplier.supplier_id,
                "supplierName": supplier.supplier_name,
                "materialCategory": material.material_category,
                "remark": purchase_order_item.remark,
                "sizeInfo": size_info,
                "warehouseUsageInfo": (
                    json.loads(purchase_order_item.related_selected_material_storage)
                    if purchase_order_item.related_selected_material_storage
                    else []
                ),
            }
        )

    purchase_order = (
        db.session.query(PurchaseOrder)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .first()
    )
    if purchase_order:
        _attach_first_purchase_hotsole_refs(result, purchase_order.bom_id)

    return jsonify(result)


@second_purchase_bp.route("/secondpurchase/savepurchase", methods=["POST"])
def save_purchase():
    bom_rid = request.json.get("bomRid")
    purchase_order_items = request.json.get("purchaseItems")
    purchase_order_rid = request.json.get("purchaseRid")
    total_bom = (
        db.session.query(TotalBom).filter(TotalBom.total_bom_rid == bom_rid).first()
    )
    total_bom_id = total_bom.total_bom_id
    order_shoe_id = total_bom.order_shoe_id
    order_shoe = (
        db.session.query(OrderShoe)
        .filter(OrderShoe.order_shoe_id == order_shoe_id)
        .first()
    )
    order_id = order_shoe.order_id
    purchase_order = PurchaseOrder(
        purchase_order_rid=purchase_order_rid,
        bom_id=total_bom_id,
        purchase_order_issue_date=datetime.datetime.now().strftime("%Y%m%d"),
        purchase_order_type="S",
        purchase_order_status="1",
        order_id=order_id,
        order_shoe_id=order_shoe_id,
    )
    db.session.add(purchase_order)
    db.session.flush()
    purchase_order_id = purchase_order.purchase_order_id
    material_list_sorted = sorted(purchase_order_items, key=itemgetter("supplierName"))
    grouped_materials = {}
    for supplier_name, items in groupby(
        material_list_sorted, key=itemgetter("supplierName")
    ):
        grouped_materials[supplier_name] = list(items)
    for supplier_name, items in grouped_materials.items():
        supplier_id = (
            db.session.query(Supplier)
            .filter(Supplier.supplier_name == supplier_name)
            .first()
            .supplier_id
        )
        supplier_id_str = str(supplier_id).zfill(4)

        purchase_divide_order_rid = purchase_order_rid + supplier_id_str
        purchase_divide_order = PurchaseDivideOrder(
            purchase_divide_order_rid=purchase_divide_order_rid,
            purchase_order_id=purchase_order_id,
            purchase_divide_order_type=(
                "N" if items[0]["materialCategory"] == 0 else "S"
            ),
            purchase_order_remark="",
            purchase_order_environmental_request="",
            shipment_address="温州市瓯海区梧田工业基地镇南路8号（健诚集团）",
            shipment_deadline="请在7-10日内交货",
        )
        db.session.add(purchase_divide_order)
        db.session.flush()

        purchase_divide_order_id = purchase_divide_order.purchase_divide_order_id

        for item in items:
            purchase_order_item = PurchaseOrderItem(
                purchase_divide_order_id=purchase_divide_order_id,
                bom_item_id=item["bomItemId"],
            )
            # 按每项材料自身大类计算用量，避免同一供应商混供烫底与其他材料时，
            # 非烫底材料被错误地按尺码分支处理而导致用量为 0。
            if item["materialCategory"] == 0:
                purchase_order_item.purchase_amount = item["purchaseAmount"]
                purchase_order_item.approval_amount = item["approvalUsage"]
                purchase_order_item.estimated_inbound_amount = item["purchaseAmount"]
            else:
                material_quantity = Decimal(0)
                approval_quantity = Decimal(0)
                for i in range(len(item["sizeInfo"])):
                    name = i + 34
                    material_quantity += Decimal(item["sizeInfo"][i]["purchaseAmount"])
                    approval_quantity += Decimal(item["sizeInfo"][i]["approvalAmount"])
                    setattr(
                        purchase_order_item,
                        f"size_{name}_purchase_amount",
                        item["sizeInfo"][i]["purchaseAmount"],
                    )
                    setattr(
                        purchase_order_item,
                        f"size_{name}_estimated_amount",
                        item["sizeInfo"][i]["purchaseAmount"],
                    )
                setattr(purchase_order_item, "purchase_amount", material_quantity)
                setattr(purchase_order_item, "approval_amount", approval_quantity)

            # find bom item
            bom_item = (
                db.session.query(BomItem)
                .filter(BomItem.bom_item_id == item["bomItemId"])
                .first()
            )
            # in case of switching new material and supplier, update the bom item
            purchase_order_item.material_specification = item["materialSpecification"]
            purchase_order_item.material_model = item["materialModel"]
            purchase_order_item.color = item["color"]
            purchase_order_item.inbound_unit = item["inboundUnit"]
            purchase_order_item.material_id = bom_item.material_id
            purchase_order_item.size_type = bom_item.size_type
            purchase_order_item.craft_name = bom_item.craft_name
            purchase_order_item.remark = item["remark"]
            purchase_order_item.related_selected_material_storage = json.dumps(
                item["warehouseUsageInfo"]
            )
            # find supplier id
            supplier_id = (
                db.session.query(Supplier)
                .filter(Supplier.supplier_name == item["supplierName"])
                .first()
                .supplier_id
            )
            # find material with supplier id
            material = (
                db.session.query(Material)
                .filter(Material.material_name == item["inboundMaterialName"])
                .filter(Material.material_supplier == supplier_id)
                .first()
            )
            if not material:
                material = Material(
                    material_name=item["inboundMaterialName"],
                    material_supplier=supplier_id,
                    material_unit=item["inboundUnit"],
                    material_type_id=item["materialTypeId"],
                    material_usage_department="1",
                )
                db.session.add(material)
                db.session.flush()
            purchase_order_item.inbound_material_id = material.material_id
            db.session.add(purchase_order_item)
            # 库存利用：数量类材料创建待审(pending)材料复用出库预占，回写明细ID
            if item["materialCategory"] == 0 and len(item["warehouseUsageInfo"]) > 0:
                _reserve_material_reuse_outbound(
                    order_id,
                    order_shoe_id,
                    item["warehouseUsageInfo"],
                    remark=f"二次采购库存利用 {purchase_order_rid}",
                )
                purchase_order_item.related_selected_material_storage = json.dumps(
                    item["warehouseUsageInfo"]
                )
                db.session.flush()

    # set the order shoe status to 1
    order_shoe_status = (
        db.session.query(OrderShoeStatus)
        .filter(OrderShoeStatus.order_shoe_id == order_shoe_id, OrderShoeStatus.current_status == 7)
        .first()
    )
    if not order_shoe_status:
        return jsonify({"message": "Order shoe status not found"}), 404
    order_shoe_status.current_status_value = 1
    db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route("/secondpurchase/getpurchasedivideorders", methods=["GET"])
def get_purchase_divide_orders():
    purchase_order_id = request.args.get("purchaseOrderId")

    # Fetch the data from the database.
    # BomItem / ProductionInstructionItem are LEFT JOINed so that items added
    # without a bom_item_id (补充采购) are still included.
    # Material is resolved via COALESCE(inbound_material_id, poi.material_id).
    # TotalPurchaseOrder is no longer used; status comes from PurchaseOrder directly.
    query = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrder,
            PurchaseOrderItem,
            BomItem,
            ProductionInstructionItem,
            Material,
            MaterialType,
            Supplier,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id
            == PurchaseOrderItem.purchase_divide_order_id,
        )
        .outerjoin(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .outerjoin(
            ProductionInstructionItem,
            BomItem.production_instruction_item_id
            == ProductionInstructionItem.production_instruction_item_id,
        )
        .join(
            Material,
            Material.material_id == db.func.coalesce(
                PurchaseOrderItem.inbound_material_id,
                PurchaseOrderItem.material_id,
            ),
        )
        .join(MaterialType, Material.material_type_id == MaterialType.material_type_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .order_by(material_order)
        .all()
    )

    # Group the results by purchase_divide_order_rid
    grouped_results = {}
    for (
        purchase_divide_order,
        purchase_order,
        purchase_order_item,
        bom_item,
        production_instruction_item,
        material,
        material_type,
        supplier,
    ) in query:
        divide_order_rid = purchase_divide_order.purchase_divide_order_rid
        if divide_order_rid not in grouped_results:
            po_status = purchase_order.purchase_order_status
            if po_status == "1":
                purchase_divide_order_status = "已保存"
            elif po_status in ("2", "3"):
                purchase_divide_order_status = "已下发"
            else:
                purchase_divide_order_status = "未处理"
            grouped_results[divide_order_rid] = {
                "purchaseDivideOrderId": divide_order_rid,
                "purchaseOrderId": purchase_divide_order.purchase_order_id,
                "supplierName": supplier.supplier_name,
                "assetsItems": [],
                "purchaseDivideOrderType": purchase_divide_order.purchase_divide_order_type,
                "remark": purchase_divide_order.purchase_order_remark,
                "evironmentalRequest": purchase_divide_order.purchase_order_environmental_request,
                "shipmentAddress": purchase_divide_order.shipment_address,
                "shipmentDeadline": purchase_divide_order.shipment_deadline,
                "purchaseDivideOrderStatus": purchase_divide_order_status,
            }

        # Append the assets item details to the corresponding group
        obj = {
            "materialId": purchase_order_item.inbound_material_id or purchase_order_item.material_id,
            "materialType": material_type.material_type_name,
            "materialName": material.material_name,
            "materialModel": purchase_order_item.material_model,
            "materialSpecification": purchase_order_item.material_specification,
            "color": purchase_order_item.color,
            "unit": material.material_unit,
            "purchaseAmount": purchase_order_item.purchase_amount,
            "remark": purchase_order_item.remark,
            "sizeType": purchase_order_item.size_type,
            "craftName": (
                production_instruction_item.pre_craft_name
                if production_instruction_item
                and production_instruction_item.pre_craft_name
                else purchase_order_item.craft_name
            ),
        }
        for size in SHOESIZERANGE:
            obj[f"size{size}Amount"] = getattr(
                purchase_order_item, f"size_{size}_purchase_amount"
            )
        grouped_results[divide_order_rid]["assetsItems"].append(obj)

    # Convert the grouped results to a list
    result = list(grouped_results.values())

    if query:
        _attach_first_purchase_hotsole_refs(
            [item for group in result for item in group["assetsItems"]],
            query[0][1].bom_id,
        )

    return jsonify(result)


@second_purchase_bp.route("/secondpurchase/editpurchaseitems", methods=["POST"])
def edit_purchase_items():
    purchase_items = request.json.get("purchaseItems")
    for item in purchase_items:
        entities = (
            db.session.query(PurchaseOrderItem, Material)
            .join(Material, PurchaseOrderItem.material_id == Material.material_id)
            .filter(
                PurchaseOrderItem.purchase_order_item_id == item["purchaseOrderItemId"]
            )
            .first()
        )
        purchase_order_item, material = entities
        material_category = material.material_category
        purchase_order_item.purchase_amount = item["purchaseAmount"]
        purchase_order_item.estimated_inbound_amount = item["purchaseAmount"]
        for i in range(len(item["sizeInfo"])):
            setattr(
                purchase_order_item,
                f"size_{i}_purchase_amount",
                item["sizeInfo"][i]["purchaseAmount"],
            )
            setattr(
                purchase_order_item,
                f"size_{i}_estimated_amount",
                item["sizeInfo"][i]["purchaseAmount"],
            )
        purchase_order_item.material_specification = item["materialSpecification"]
        purchase_order_item.material_model = item["materialModel"]
        purchase_order_item.color = item["color"]
        purchase_order_item.inbound_unit = item["inboundUnit"]
        purchase_order_item.remark = item["remark"]
        # find supplier id
        supplier_id = (
            db.session.query(Supplier)
            .filter(Supplier.supplier_name == item["supplierName"])
            .first()
            .supplier_id
        )
        # find material with supplier id
        material = (
            db.session.query(Material)
            .filter(Material.material_name == item["inboundMaterialName"])
            .filter(Material.material_supplier == supplier_id)
            .first()
        )
        if not material:
            material = Material(
                material_name=item["inboundMaterialName"],
                material_supplier=supplier_id,
                material_unit=item["inboundUnit"],
                material_type_id=item["materialTypeId"],
                material_usage_department="1",
            )
            db.session.add(material)
            db.session.flush()
        purchase_order_item.inbound_material_id = material.material_id
        # 保存时按厂家归并：确保采购项落在同一采购订单下对应厂家的分采购订单，
        # 既处理本次改厂家，也修复历史遗留的「厂家未合并」数据。
        current_divide_order = (
            db.session.query(PurchaseDivideOrder)
            .filter(
                PurchaseDivideOrder.purchase_divide_order_id
                == purchase_order_item.purchase_divide_order_id
            )
            .first()
        )
        if current_divide_order:
            parent_purchase_order = (
                db.session.query(PurchaseOrder)
                .filter(
                    PurchaseOrder.purchase_order_id
                    == current_divide_order.purchase_order_id
                )
                .first()
            )
            target_rid = parent_purchase_order.purchase_order_rid + str(
                supplier_id
            ).zfill(4)
            if current_divide_order.purchase_divide_order_rid != target_rid:
                target_divide_order = (
                    db.session.query(PurchaseDivideOrder)
                    .filter(
                        PurchaseDivideOrder.purchase_divide_order_rid == target_rid
                    )
                    .first()
                )
                if not target_divide_order:
                    target_divide_order = PurchaseDivideOrder(
                        purchase_divide_order_rid=target_rid,
                        purchase_order_id=parent_purchase_order.purchase_order_id,
                        purchase_divide_order_type=current_divide_order.purchase_divide_order_type,
                        purchase_order_remark=current_divide_order.purchase_order_remark,
                        purchase_order_environmental_request=current_divide_order.purchase_order_environmental_request,
                        shipment_address=current_divide_order.shipment_address,
                        shipment_deadline=current_divide_order.shipment_deadline,
                        total_purchase_order_id=current_divide_order.total_purchase_order_id,
                    )
                    db.session.add(target_divide_order)
                    db.session.flush()
                old_divide_order_id = purchase_order_item.purchase_divide_order_id
                purchase_order_item.purchase_divide_order_id = (
                    target_divide_order.purchase_divide_order_id
                )
                db.session.flush()
                # 若原分采购订单已无采购项，则删除该空订单
                remaining_count = (
                    db.session.query(PurchaseOrderItem)
                    .filter(
                        PurchaseOrderItem.purchase_divide_order_id
                        == old_divide_order_id
                    )
                    .count()
                )
                if remaining_count == 0:
                    db.session.query(PurchaseDivideOrder).filter(
                        PurchaseDivideOrder.purchase_divide_order_id
                        == old_divide_order_id
                    ).delete()
        if purchase_order_item.related_selected_material_storage:
            # 撤销旧的库存利用待审预占
            _release_material_reuse_reservation(
                json.loads(purchase_order_item.related_selected_material_storage)
            )
        # 数量类材料重新创建待审材料复用出库预占，回写明细ID
        if material_category == 0 and len(item["warehouseUsageInfo"]) > 0:
            reuse_purchase_order = (
                db.session.query(PurchaseOrder)
                .join(
                    PurchaseDivideOrder,
                    PurchaseDivideOrder.purchase_order_id
                    == PurchaseOrder.purchase_order_id,
                )
                .filter(
                    PurchaseDivideOrder.purchase_divide_order_id
                    == purchase_order_item.purchase_divide_order_id
                )
                .first()
            )
            _reserve_material_reuse_outbound(
                reuse_purchase_order.order_id,
                reuse_purchase_order.order_shoe_id,
                item["warehouseUsageInfo"],
                remark=f"二次采购库存利用 {reuse_purchase_order.purchase_order_rid}",
            )
        purchase_order_item.related_selected_material_storage = json.dumps(
            item["warehouseUsageInfo"]
        )
        db.session.flush()

    db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route("/purchaseorder/reverttooriginalbomitem", methods=["PATCH"])
def revert_to_original_bom_item():
    bom_ids = request.get_json()
    response = (
        db.session.query(PurchaseOrderItem, BomItem, ProductionInstructionItem)
        .join(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .join(
            ProductionInstructionItem,
            BomItem.production_instruction_item_id
            == ProductionInstructionItem.production_instruction_item_id,
        )
        .filter(BomItem.bom_item_id.in_(bom_ids))
        .all()
    )
    for purchase_order_item, bom_item, production_instruction_item in response:
        bom_item.material_specification = (
            production_instruction_item.material_specification
        )
        bom_item.material_model = production_instruction_item.material_model
        bom_item.bom_item_color = production_instruction_item.color
        bom_item.material_id = production_instruction_item.material_id
        bom_item.material_second_type = production_instruction_item.material_second_type
    db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route("/secondpurchase/savepurchasedivideorders", methods=["POST"])
def save_purchase_divide_orders():
    purchase_divide_orders = request.json.get("purchaseDivideOrders")
    for order in purchase_divide_orders:
        purchase_divide_order = (
            db.session.query(PurchaseDivideOrder)
            .filter(
                PurchaseDivideOrder.purchase_divide_order_rid
                == order["purchaseDivideOrderId"]
            )
            .first()
        )
        purchase_divide_order.purchase_order_remark = order["remark"]
        purchase_divide_order.purchase_order_environmental_request = order[
            "evironmentalRequest"
        ]
        purchase_divide_order.shipment_address = order["shipmentAddress"]
        purchase_divide_order.shipment_deadline = order["shipmentDeadline"]
        db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route(
    "/secondpurchase/submitpurchasedivideorders", methods=["POST"]
)
def submit_purchase_divide_orders():
    purchase_order_id = request.json.get("purchaseOrderId")
    order_info = (
        db.session.query(PurchaseOrder, TotalBom, OrderShoe, Order, Shoe)
        .join(TotalBom, TotalBom.total_bom_id == PurchaseOrder.bom_id)
        .join(OrderShoe, OrderShoe.order_shoe_id == TotalBom.order_shoe_id)
        .join(Order, Order.order_id == OrderShoe.order_id)
        .join(Shoe, Shoe.shoe_id == OrderShoe.shoe_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .first()
    )
    order_id = order_info.Order.order_id
    order_shoe_id = order_info.OrderShoe.order_shoe_id
    order_rid = order_info.Order.order_rid
    order_shoe_rid = order_info.Shoe.shoe_rid
    order_size_table = order_info.Order.order_size_table
    order_size_dict = json.loads(order_size_table)
    batch_info_type_name = (
        db.session.query(BatchInfoType)
        .join(Order, BatchInfoType.batch_info_type_id == Order.batch_info_type_id)
        .filter(Order.order_id == order_id)
        .first()
        .batch_info_type_name
    )
    materials_data = []
    query = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrder,
            PurchaseOrderItem,
            BomItem,
            Material,
            MaterialType,
            Supplier,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id
            == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .join(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .join(
            ProductionInstructionItem,
            BomItem.production_instruction_item_id
            == ProductionInstructionItem.production_instruction_item_id,
        )
        .join(Material, PurchaseOrderItem.inbound_material_id == Material.material_id)
        .join(MaterialType, Material.material_type_id == MaterialType.material_type_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .all()
    )
    for (
        purchase_divide_order,
        purchase_order,
        purchase_order_item,
        bom_item,
        material,
        material_type,
        supplier,
    ) in query:
        current_time_stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")[:-5]
        random_string = randomIdGenerater(6)
        supplier_id_string = str(supplier.supplier_id).zfill(4)
        total_purchase_order_rid = (
            "T" + current_time_stamp + random_string + "S" + supplier_id_string
        )
        total_purchase_order = TotalPurchaseOrder(
            total_purchase_order_rid=total_purchase_order_rid,
            supplier_id=supplier.supplier_id,
            create_date=datetime.datetime.now(),
            total_purchase_order_remark="",
            total_purchase_order_environmental_request="",
            shipment_address="温州市瓯海区梧田工业基地镇南路8号（健诚集团）",
            shipment_deadline="请在7-10日内交货",
            total_purchase_order_status="2",
        )
        db.session.add(total_purchase_order)
        db.session.flush()
        purchase_divide_order.total_purchase_order_id = (
            total_purchase_order.total_purchase_order_id
        )
        materials_data.append(
            {
                "supplier_name": supplier.supplier_name,
                "material_name": material.material_name,
                "model": purchase_order_item.material_model or "",
                "specification": purchase_order_item.material_specification or "",
                "color": purchase_order_item.color or "",
                "approval_amount": purchase_order_item.approval_amount,  # Assuming bom_item has approval quantity
                "purchase_amount": purchase_order_item.purchase_amount,
            }
        )

        material_id = purchase_order_item.material_id
        material_quantity = purchase_order_item.purchase_amount
        material_specification = purchase_order_item.material_specification if purchase_order_item.material_specification else ""
        material_model = purchase_order_item.material_model if purchase_order_item.material_model else ""
        color = purchase_order_item.color if purchase_order_item.color else ""
        remark = purchase_order_item.remark
        size_type = purchase_order_item.size_type
        # don't create material storage if the quantity is 0
        if material_quantity == 0:
            continue
    purchase_order_status = "2"
    db.session.query(PurchaseOrder).filter(
        PurchaseOrder.purchase_order_rid == purchase_order_id
    ).update({"purchase_order_status": purchase_order_status})
    db.session.flush()
    purchase_divide_orders = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrderItem,
            PurchaseOrder,
            BomItem,
            ProductionInstructionItem,
            Material,
            Supplier,
            Color,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id
            == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .join(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .join(
            ProductionInstructionItem,
            ProductionInstructionItem.production_instruction_item_id
            == BomItem.production_instruction_item_id,
        )
        .join(Material, PurchaseOrderItem.inbound_material_id == Material.material_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .join(Bom, BomItem.bom_id == Bom.bom_id)
        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
        .join(ShoeType, OrderShoeType.shoe_type_id == ShoeType.shoe_type_id)
        .join(Color, ShoeType.color_id == Color.color_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .all()
    )

    # Dictionary to keep track of processed PurchaseDivideOrders
    purchase_divide_order_dict = {}
    size_purchase_divide_order_dict = {}
    if (
        os.path.exists(
            os.path.join(FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order")
        )
        == False
    ):
        os.mkdir(
            os.path.join(FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order")
        )
    customer = (
        db.session.query(Customer)
        .join(Order, Order.customer_id == Customer.customer_id)
        .filter(Order.order_id == order_id)
        .first()
    )
    customer_name = customer.customer_name if customer else ""
    customer_brand = customer.customer_brand if customer else ""
    _hotsole_processed = set()

    # Iterate through the query results and group items by PurchaseDivideOrder
    for (
        purchase_divide_order,
        purchase_order_item,
        purchase_order,
        bom_item,
        production_instruction_item,
        material,
        supplier,
        color,
    ) in purchase_divide_orders:
        purchase_order_id = purchase_divide_order.purchase_divide_order_rid
        # 按每项材料自身类别路由：烫底/大底/中底/楦头等尺码材料走尺码表分支，
        # 其余（辅料/面料等）走普通分支。这样同一分采购订单即使混有烫底和其他
        # 材料，也能分别生成正确的 Excel，而不会因整单类型而丢失非烫底材料。
        # 面料(S)按 category 决定：category==1 时也走尺码表分支（用客人码）。烫底不变。
        # 辅料(A)按 category 决定：category==1 时与烫底/大底一样走尺码表分支（用大底码）。
        if not _is_size_material(production_instruction_item, material):
            if purchase_order_id not in purchase_divide_order_dict:
                purchase_divide_order_dict[purchase_order_id] = {
                    "供应商": supplier.supplier_name,
                    "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                    "备注": purchase_divide_order.purchase_order_remark,
                    "环保要求": purchase_divide_order.purchase_order_environmental_request,
                    "发货地址": purchase_divide_order.shipment_address,
                    "交货期限": purchase_divide_order.shipment_deadline,
                    "客户名": customer_name,
                    "商标": customer_brand,
                    "订单信息": order_rid,
                    "seriesData": [],
                }

            # Build the base item dict for this PurchaseOrderItem
            _base_item = {
                "物品名称": (
                    material.material_name
                    + " "
                    + (
                        purchase_order_item.material_model
                        if purchase_order_item.material_model
                        else ""
                    )
                    + " "
                    + (
                        purchase_order_item.material_specification
                        if purchase_order_item.material_specification
                        else ""
                    )
                    + " "
                    + (
                        purchase_order_item.color
                        if purchase_order_item.color
                        else ""
                    )
                ),
                "型号": (
                    material.material_name
                    + " "
                    + purchase_order_item.material_model
                    if purchase_order_item.material_model
                    else ""
                ),
                "类别": (
                    purchase_order_item.material_specification
                    if purchase_order_item.material_specification
                    else ""
                ),
                "数量": purchase_order_item.purchase_amount,
                "单位": material.material_unit,
                "备注": purchase_order_item.remark,
                "用途说明": "",
                # Internal fields used by split_zipper_orders (stripped before Excel output)
                "_material_name": material.material_name,
                "_shoe_color": color.color_name or "",
                "_material_color": purchase_order_item.color or "",
                "_model": purchase_order_item.material_model or "",
                "_spec": purchase_order_item.material_specification or "",
                "_factory_no": order_shoe_rid,
                "_material_type_id": material.material_type_id,
                "_zipper_pair_id": None,  # filled below from BOM lookup
            }
            # For accessory items (non-standard), split quantity by shoe color
            if material.material_type_id not in _ACCESSORY_SPLIT_EXCLUDE_TYPES:
                # 鞋眼按 (颜色,配对组) 拆分，配对鞋眼与单独鞋眼各自成行
                _split_by_pair = (
                    "鞋眼" in (material.material_name or "")
                    and "垫片" not in (purchase_order_item.material_model or "")
                )
                color_splits = _split_accessory_by_order_shoe(
                    purchase_order.order_shoe_id,
                    purchase_order_item,
                    bom_item,
                    split_by_pair=_split_by_pair,
                )
                for _shoe_color_name, _color_amount, _pair_id, _row_key in color_splits:
                    _item_copy = dict(_base_item)
                    _item_copy["数量"] = _color_amount
                    _item_copy["_shoe_color"] = _shoe_color_name or ""
                    _item_copy["_zipper_pair_id"] = _pair_id
                    _item_copy["_row_key"] = _row_key
                    purchase_divide_order_dict[purchase_order_id]["seriesData"].append(_item_copy)
            else:
                purchase_divide_order_dict[purchase_order_id]["seriesData"].append(_base_item)
        else:
            # 获取 order_size_table 并转换为字典
            order_size_table = (
                db.session.query(Order)
                .filter(Order.order_id == order_id)
                .first()
                .order_size_table
            )
            if order_size_table:
                order_size_table = json.loads(order_size_table)
            else:
                order_size_table = {}  # 确保是字典

            # 获取 batch_info_type 信息
            batch_info_type = (
                db.session.query(BatchInfoType, Order)
                .join(
                    Order, Order.batch_info_type_id == BatchInfoType.batch_info_type_id
                )
                .filter(Order.order_id == order_id)
                .first()
            )

            # 1️⃣ 创建 "客人码" -> "实际尺码" 映射
            customer_size_map = {}  # { "7.5": 34, "8.0": 35, "8.5": 36 }
            for i in SHOESIZERANGE:
                size_name = getattr(
                    batch_info_type.BatchInfoType, f"size_{i}_name", None
                )
                if size_name:
                    customer_size_map[size_name] = (
                        i  # 例如 {"7.5": 34, "8.0": 35, "8.5": 36}
                    )

            # 2️⃣ 确保 `order_size_table` 至少有 `客人码`
            if "客人码" not in order_size_table or not order_size_table["客人码"]:
                order_size_table["客人码"] = list(
                    customer_size_map.keys()
                )  # 从 batch_info_type 生成客人码

            # 3️⃣ 根据 `material_name` 选择合适的尺码来源
            if "烫底" in material.material_name:
                size_values = order_size_table.get(
                    "大底", order_size_table["客人码"]
                )  # 兜底使用 `客人码`
            elif _is_accessory_item(production_instruction_item, material):
                size_values = (
                    order_size_table.get("大底", order_size_table["客人码"])
                    if _is_size_accessory(production_instruction_item, material)
                    else order_size_table["客人码"]
                )
            elif "大底" in material.material_name:
                size_values = order_size_table.get(
                    "大底", order_size_table["客人码"]
                )
            elif "中底" in material.material_name:
                size_values = order_size_table.get("中底", order_size_table["客人码"])
            elif "楦头" in material.material_name:
                size_values = order_size_table.get("楦头", order_size_table["客人码"])
            else:
                size_values = order_size_table["客人码"]
            if "烫底" in material.material_name:
                # 二次采购替换烫底厂家时，只改写 inbound_material_id（新供应商料号），
                # BOM 仍引用原料号。故按 BOM 原始 material_id 匹配，避免换厂后查不到
                # 烫底 BOM 行而漏掉烫底采购单。
                bom_material_id = (
                    bom_item.material_id if bom_item else purchase_order_item.material_id
                )
                # 烫底 BOM 行按 material_id 聚合所有颜色（不区分规格），故去重键也不能
                # 含规格，否则同一材料多规格会重复整组颜色行。
                hotsole_key = (purchase_order_id, bom_material_id)
                if hotsole_key not in _hotsole_processed:
                    _hotsole_processed.add(hotsole_key)
                    hotsole_bom_rows = (
                        db.session.query(BomItem, Bom, Color)
                        .join(Bom, BomItem.bom_id == Bom.bom_id)
                        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
                        .join(ShoeType, ShoeType.shoe_type_id == OrderShoeType.shoe_type_id)
                        .join(Color, Color.color_id == ShoeType.color_id)
                        .filter(
                            Bom.total_bom_id == purchase_order.bom_id,
                            BomItem.material_id == bom_material_id,
                        )
                        .order_by(OrderShoeType.order_shoe_type_id, BomItem.bom_item_id)
                        .all()
                    )
                    # 通过 order_shoe_type_id 关联同鞋型的一次BOM（bom_type=0），
                    # 找到烫底大类（material_type='H'）中非烫底加工的材料作为「使用材料」
                    ost_to_second_bom_id = {
                        bom.order_shoe_type_id: bi.bom_id
                        for bi, bom, _ in hotsole_bom_rows
                    }
                    use_material_map = {}
                    if ost_to_second_bom_id:
                        use_material_rows = (
                            db.session.query(BomItem, Material, Bom, Supplier)
                            .join(Bom, BomItem.bom_id == Bom.bom_id)
                            .join(Material, BomItem.material_id == Material.material_id)
                            .join(Supplier, Material.material_supplier == Supplier.supplier_id)
                            .join(
                                ProductionInstructionItem,
                                BomItem.production_instruction_item_id == ProductionInstructionItem.production_instruction_item_id,
                            )
                            .filter(
                                Bom.order_shoe_type_id.in_(list(ost_to_second_bom_id.keys())),
                                Bom.bom_type == 0,
                                BomItem.material_id != bom_material_id,
                                ProductionInstructionItem.material_type == "H",
                            )
                            .order_by(BomItem.bom_item_id)
                            .all()
                        )
                        for um_bi, um_mat, um_bom, um_sup in use_material_rows:
                            second_bom_id = ost_to_second_bom_id.get(um_bom.order_shoe_type_id)
                            if second_bom_id and second_bom_id not in use_material_map:
                                use_material_map[second_bom_id] = (
                                    um_sup.supplier_name
                                    + um_mat.material_name
                                    + (" " + um_bi.material_model if um_bi.material_model else "")
                                    + (" " + um_bi.material_specification if um_bi.material_specification else "")
                                    + (" " + um_bi.bom_item_color if um_bi.bom_item_color else "")
                                )
                    hotsole_craft_map = _resolve_hotsole_crafts([r[0] for r in hotsole_bom_rows])
                    for hotsole_bi, _, color_row in hotsole_bom_rows:
                        obj = {
                            "物品名称": material.material_name,
                            "使用材料": use_material_map.get(hotsole_bi.bom_id, material.material_name),
                            "工厂型号": order_shoe_rid,
                            "鞋面颜色": color_row.color_name,
                            "工艺说明": hotsole_craft_map.get(hotsole_bi.bom_item_id, hotsole_bi.craft_name),
                            "备注": hotsole_bi.remark,
                        }
                        for index, size_value in enumerate(size_values):
                            customer_value = order_size_table["客人码"][index]
                            if customer_value in customer_size_map:
                                actual_size = customer_size_map[customer_value]
                                obj[size_value] = getattr(hotsole_bi, f"size_{actual_size}_total_usage", 0) or 0
                        size_dict_key = purchase_order_id + "::烫底"
                        if size_dict_key not in size_purchase_divide_order_dict:
                            size_purchase_divide_order_dict[size_dict_key] = {
                                "供应商": supplier.supplier_name,
                                "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                                "备注": purchase_divide_order.purchase_order_remark,
                                "客户名": customer_name,
                                "商标": customer_brand,
                                "环保要求": purchase_divide_order.purchase_order_environmental_request,
                                "发货地址": purchase_divide_order.shipment_address,
                                "交货期限": purchase_divide_order.shipment_deadline,
                                "订单信息": order_rid,
                                "pdo_rid": purchase_order_id,
                                "分类": "烫底",
                                "seriesData": [],
                            }
                        size_purchase_divide_order_dict[size_dict_key]["seriesData"].append(obj)
                continue
            elif _is_size_accessory(production_instruction_item, material):
                size_dict_key = purchase_order_id + "::辅料尺码"
                if size_dict_key not in size_purchase_divide_order_dict:
                    size_purchase_divide_order_dict[size_dict_key] = {
                        "供应商": supplier.supplier_name,
                        "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                        "备注": purchase_divide_order.purchase_order_remark,
                        "客户名": customer_name,
                        "商标": customer_brand,
                        "环保要求": purchase_divide_order.purchase_order_environmental_request,
                        "发货地址": purchase_divide_order.shipment_address,
                        "交货期限": purchase_divide_order.shipment_deadline,
                        "订单信息": order_rid,
                        "pdo_rid": purchase_order_id,
                        "分类": "辅料尺码",
                        "seriesData": [],
                    }
                size_purchase_divide_order_dict[size_dict_key]["seriesData"].extend(
                    _build_size_accessory_rows(
                        purchase_order,
                        purchase_order_item,
                        bom_item,
                        material,
                        order_shoe_rid,
                        size_values,
                        order_size_table,
                        customer_size_map,
                    )
                )
                continue
            else:
            # 4️⃣ 转换为实际尺码并构造最终的 obj
                # 尺码面料（S）没有单独的物品名称列，把名称/型号/规格/颜色合并填入型号列
                is_size_fabric = (
                    production_instruction_item is not None
                    and production_instruction_item.material_type == "S"
                )
                item_full_name = (
                    material.material_name
                    + " "
                    + (bom_item.material_model if bom_item.material_model else "")
                    + " "
                    + (
                        bom_item.material_specification
                        if bom_item.material_specification
                        else ""
                    )
                    + " "
                    + (bom_item.bom_item_color if bom_item.bom_item_color else "")
                )
                obj = {
                    "物品名称": item_full_name,
                    "型号": (
                        item_full_name
                        if is_size_fabric
                        else (
                            material.material_name + " " + purchase_order_item.material_model
                            if purchase_order_item.material_model
                            else ""
                        )
                    ),
                    "类别": (
                        ""
                        if is_size_fabric
                        else (
                            purchase_order_item.material_specification
                            or (
                                (purchase_order_item.color or "")
                                if ("大底" in material.material_name or "中底" in material.material_name)
                                else ""
                            )
                        )
                    ),
                    "备注": bom_item.remark,
                }
                for index, size_value in enumerate(size_values):
                    customer_value = order_size_table["客人码"][index]
                    if customer_value in customer_size_map:
                        actual_size = customer_size_map[customer_value]  # 例如 7.5 -> 34
                        obj[size_value] = getattr(
                            purchase_order_item, f"size_{actual_size}_purchase_amount", 0
                        )

            # 5️⃣ 添加到 seriesData
            # 面料(S)用客人码、底材(O/M)用大底码，尺码列不同，需拆成两张单独导出
            size_group = "面料" if is_size_fabric else "底材"
            size_dict_key = purchase_order_id + "::" + size_group
            if size_dict_key not in size_purchase_divide_order_dict:
                size_purchase_divide_order_dict[size_dict_key] = {
                    "供应商": supplier.supplier_name,
                    "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                    "备注": purchase_divide_order.purchase_order_remark,
                    "客户名": customer_name,
                    "商标": customer_brand,
                    "环保要求": purchase_divide_order.purchase_order_environmental_request,
                    "发货地址": purchase_divide_order.shipment_address,
                    "交货期限": purchase_divide_order.shipment_deadline,
                    "订单信息": order_rid,
                    "pdo_rid": purchase_order_id,
                    "分类": size_group,
                    "seriesData": [],
                }

            size_purchase_divide_order_dict[size_dict_key]["seriesData"].append(obj)
    customer = (
        db.session.query(Order, Customer)
        .join(Customer, Order.customer_id == Customer.customer_id)
        .filter(Order.order_id == order_id)
        .first()
    )
    customer_name = customer.Customer.customer_name
    brand_name = customer.Customer.customer_brand
    template_path = os.path.join(FILE_STORAGE_PATH, "材料统计表模板.xlsx")

    materials_output_path = os.path.join(
        FILE_STORAGE_PATH,
        order_rid,
        order_shoe_rid,
        "purchase_order",
        "二次材料统计表.xlsx",
    )

    generate_material_statistics_file(
        template_path=template_path,
        save_path=materials_output_path,
        order_rid=order_rid,
        order_shoe_rid=order_shoe_rid,
        customer_name=customer_name,
        materials_data=materials_data,
    )
    generated_files = []
    # Split into standard, zipper 辅料订购单, and other 辅料订购单 formats
    standard_pdo_dict, zipper_pdo_dict, other_acc_pdo_dict = split_second_purchase_orders(
        purchase_divide_order_dict, _get_shoe_color_rank(order_shoe_id)
    )
    template_path = os.path.join(FILE_STORAGE_PATH, "标准采购订单.xlsx")
    size_template_path = os.path.join(FILE_STORAGE_PATH, "新标准采购订单尺码版.xlsx")
    hotsole_template_path = os.path.join(
        FILE_STORAGE_PATH, "烫底标准采购订单.xlsx"
    )
    for purchase_order_id, data in standard_pdo_dict.items():
        if not data["seriesData"]:
            continue
        new_file_path = os.path.join(
            FILE_STORAGE_PATH,
            order_rid,
            order_shoe_rid,
            "purchase_order",
            purchase_order_id + "_" + data["供应商"] + ".xlsx",
        )
        generate_excel_file(template_path, new_file_path, data)
        generated_files.append(new_file_path)
    for purchase_order_id, data in zipper_pdo_dict.items():
        new_file_path = os.path.join(
            FILE_STORAGE_PATH,
            order_rid,
            order_shoe_rid,
            "purchase_order",
            purchase_order_id + "_" + data["供应商"] + "_拉链.xlsx",
        )
        generate_accessory_purchase_order(new_file_path, data)
        generated_files.append(new_file_path)
    for purchase_order_id, data in other_acc_pdo_dict.items():
        new_file_path = os.path.join(
            FILE_STORAGE_PATH,
            order_rid,
            order_shoe_rid,
            "purchase_order",
            purchase_order_id + "_" + data["供应商"] + "_辅料.xlsx",
        )
        generate_accessory_purchase_order(new_file_path, data)
        generated_files.append(new_file_path)
    shoe_size_names = get_order_batch_type_helper(order_id)
    for purchase_order_id, data in size_purchase_divide_order_dict.items():
        file_suffix = "_" + data.get("分类", "") if data.get("分类") else ""
        new_file_path = os.path.join(
            FILE_STORAGE_PATH,
            order_rid,
            order_shoe_rid,
            "purchase_order",
            data.get("pdo_rid", purchase_order_id) + "_" + data["供应商"] + file_suffix + ".xlsx",
        )
        data["shoe_size_names"] = shoe_size_names
        if "烫底" in data["seriesData"][0]["物品名称"]:
            generate_hotsole_excel_file(
                hotsole_template_path, new_file_path, data
            )
        else:
            generate_size_excel_file(size_template_path, new_file_path, data)
        generated_files.append(new_file_path)
    zip_file_path = os.path.join(
        FILE_STORAGE_PATH,
        order_rid,
        order_shoe_rid,
        "purchase_order",
        "二次采购订单.zip",
    )
    with zipfile.ZipFile(zip_file_path, "w") as zipf:
        for file in generated_files:
            # Extract purchase_order_id from the filename and check if it ends with 'F'
            filename = os.path.basename(file)
            purchase_order_id = filename.split("_")[0]  # Get the part before "_供应商"
            if len(purchase_order_id) >= 5 and purchase_order_id[-5] == "S":
                zipf.write(file, filename)  # Add the file to the zip

    processor: EventProcessor = current_app.config["event_processor"]
    try:
        event_arr = []
        for operation_id in [52, 53]:
            event = Event(
                staff_id=3,
                handle_time=datetime.datetime.now(),
                operation_id=operation_id,
                event_order_id=order_id,
                event_order_shoe_id=order_shoe_id,
            )
            processor.processEvent(event)
            event_arr.append(event)
    except Exception:
        return jsonify({"status": "event processor error"}), 500
    db.session.add_all(event_arr)
    db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route("/secondpurchase/advanceprocess", methods=["POST"])
def advance_process():
    purchase_order_id = request.json.get("purchaseOrderId")
    purchase_order = (
        db.session.query(PurchaseOrder)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .first()
    )
    purchase_order.purchase_order_status = "2"
    order_shoe_id = purchase_order.order_shoe_id
    order_id = purchase_order.order_id
    order_shoe_rid = (
        db.session.query(OrderShoe, Shoe)
        .join(Shoe, OrderShoe.shoe_id == Shoe.shoe_id)
        .filter(OrderShoe.order_shoe_id == order_shoe_id)
        .first()
        .Shoe.shoe_rid
    )
    order_rid = (
        db.session.query(Order).filter(Order.order_id == order_id).first().order_rid
    )
    materials_data = []
    query = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrder,
            PurchaseOrderItem,
            BomItem,
            Material,
            MaterialType,
            Supplier,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id
            == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .join(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .join(Material, BomItem.material_id == Material.material_id)
        .join(MaterialType, Material.material_type_id == MaterialType.material_type_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_id)
        .all()
    )
    for (
        purchase_divide_order,
        purchase_order,
        purchase_order_item,
        bom_item,
        material,
        material_type,
        supplier,
    ) in query:
        materials_data.append(
            {
                "supplier_name": supplier.supplier_name,
                "material_name": material.material_name,
                "model": bom_item.material_model or "",
                "specification": bom_item.material_specification or "",
                "color": purchase_order_item.color or "",
                "approval_amount": bom_item.total_usage,  # Assuming bom_item has approval quantity
                "purchase_amount": purchase_order_item.purchase_amount,
            }
        )
    customer_name = (
        db.session.query(Order, Customer)
        .join(Customer, Order.customer_id == Customer.customer_id)
        .filter(Order.order_id == order_id)
        .first()
        .Customer.customer_name
    )
    template_path = os.path.join(FILE_STORAGE_PATH, "材料统计表模板.xlsx")

    materials_output_path = os.path.join(
        FILE_STORAGE_PATH,
        order_rid,
        order_shoe_rid,
        "purchase_order",
        "材料统计表.xlsx",
    )

    generate_material_statistics_file(
        template_path=template_path,
        save_path=materials_output_path,
        order_rid=order_rid,
        order_shoe_rid=order_shoe_rid,
        customer_name=customer_name,
        materials_data=materials_data,
    )
    db.session.flush()
    processor: EventProcessor = current_app.config["event_processor"]
    try:
        event_arr = []
        for operation_id in [52, 53]:
            event = Event(
                staff_id=3,
                handle_time=datetime.datetime.now(),
                operation_id=operation_id,
                event_order_id=order_id,
                event_order_shoe_id=order_shoe_id,
            )
            processor.processEvent(event)
            event_arr.append(event)
    except Exception:
        return jsonify({"status": "event processor error"}), 500
    db.session.add_all(event_arr)
    db.session.commit()
    return jsonify({"status": "success"})


@second_purchase_bp.route("/logistics/getmaterialstoragesimiliar", methods=["GET"])
def get_material_storage_similiar():
    material_id = request.args.get("materialId")
    material_model = request.args.get("materialModel")
    material = (
        db.session.query(Material).filter(Material.material_id == material_id).first()
    )
    material_category = material.material_category
    material_storage = (
        db.session.query(
            MaterialStorage, SPUMaterial, Material, Supplier, Order, OrderStatus, OrderShoe, Shoe
        )
        .join(SPUMaterial, MaterialStorage.spu_material_id == SPUMaterial.spu_material_id)
        .join(Material, SPUMaterial.material_id == Material.material_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .outerjoin(Order, MaterialStorage.order_id == Order.order_id)
        .outerjoin(OrderStatus, OrderStatus.order_id == Order.order_id)
        .outerjoin(
            OrderShoe, MaterialStorage.order_shoe_id == OrderShoe.order_shoe_id
        )
        .outerjoin(Shoe, OrderShoe.shoe_id == Shoe.shoe_id)
        .filter(SPUMaterial.material_id == material_id)
        .filter(SPUMaterial.material_model == material_model)
        .filter(MaterialStorage.current_amount > 0)
        .filter(
            or_(
                MaterialStorage.order_id.is_(None),
                and_(
                    MaterialStorage.material_storage_status == "2",
                    OrderStatus.order_current_status > 9,
                ),
            )
        )
        .all()
    )
    result = [
        {
            "similiarType": 0,
            "materialStorageId": storage.MaterialStorage.material_storage_id,
            "actualInboundAmount": storage.MaterialStorage.current_amount,
            "unitPrice": storage.MaterialStorage.unit_price,
            "materialName": storage.Material.material_name,
            "materialModel": storage.SPUMaterial.material_model,
            "materialSpecification": storage.SPUMaterial.material_specification,
            "color": storage.SPUMaterial.color,
            "unit": storage.Material.material_unit,
            "supplierName": storage.Supplier.supplier_name,
            "purchaseAmount": storage.MaterialStorage.current_amount,
            "orderRid": storage.Order.order_rid if storage.Order else "",
            "orderShoeRid": storage.Shoe.shoe_rid if storage.Shoe else "",
        }
        for storage in material_storage
    ]
    return jsonify(result)


@second_purchase_bp.route("/logistics/getselectedmaterialstorage", methods=["GET"])
def get_selected_material_storage():
    warehouseUsageInfo = request.args.get("warehouseUsageInfo")
    warehouseUsageInfo = json.loads(warehouseUsageInfo)
    result = []
    for item in warehouseUsageInfo:
        material_storage_id = item["materialStorageId"]
        similiar_type = item["similiarType"]
        material_storage = (
            db.session.query(
                MaterialStorage,
                SPUMaterial,
                Material,
                Supplier,
                Order,
                OrderStatus,
                OrderShoe,
                Shoe,
            )
            .join(SPUMaterial, MaterialStorage.spu_material_id == SPUMaterial.spu_material_id)
            .join(Material, SPUMaterial.material_id == Material.material_id)
            .join(Supplier, Material.material_supplier == Supplier.supplier_id)
            .outerjoin(Order, MaterialStorage.order_id == Order.order_id)
            .outerjoin(OrderStatus, OrderStatus.order_id == Order.order_id)
            .outerjoin(
                OrderShoe, MaterialStorage.order_shoe_id == OrderShoe.order_shoe_id
            )
            .outerjoin(Shoe, OrderShoe.shoe_id == Shoe.shoe_id)
            .filter(MaterialStorage.material_storage_id == material_storage_id)
            .first()
        )
        result.append(
            {
                "similiarType": 0,
                "materialStorageId": material_storage.MaterialStorage.material_storage_id,
                "actualInboundAmount": material_storage.MaterialStorage.current_amount,
                "unitPrice": material_storage.MaterialStorage.unit_price,
                "materialName": material_storage.Material.material_name,
                "materialModel": material_storage.SPUMaterial.material_model,
                "materialSpecification": material_storage.SPUMaterial.material_specification,
                "color": material_storage.SPUMaterial.color,
                "unit": material_storage.Material.material_unit,
                "supplierName": material_storage.Supplier.supplier_name,
                "purchaseAmount": material_storage.MaterialStorage.current_amount,
                "orderRid": (
                    material_storage.Order.order_rid
                    if material_storage.Order
                    else ""
                ),
                "orderShoeRid": (
                    material_storage.Shoe.shoe_rid if material_storage.Shoe else ""
                ),
            }
        )
    return jsonify(result)


@second_purchase_bp.route("/secondpurchase/downloadpurchaseorderzip", methods=["GET"])
def download_purchase_order_zip():
    order_rid = request.args.get("orderrid")
    order_shoe_rid = request.args.get("ordershoerid")

    # Find the submitted purchase order for this order+shoe
    order_shoe_info = (
        db.session.query(PurchaseOrder, OrderShoe, Order, Shoe)
        .join(OrderShoe, OrderShoe.order_shoe_id == PurchaseOrder.order_shoe_id)
        .join(Order, Order.order_id == PurchaseOrder.order_id)
        .join(Shoe, Shoe.shoe_id == OrderShoe.shoe_id)
        .filter(Order.order_rid == order_rid, Shoe.shoe_rid == order_shoe_rid)
        .filter(PurchaseOrder.purchase_order_type == "S")
        .first()
    )
    if not order_shoe_info:
        return jsonify({"message": "采购订单未找到"}), 404

    purchase_order_rid = order_shoe_info.PurchaseOrder.purchase_order_rid
    order_id = order_shoe_info.Order.order_id

    # Regenerate Excel files from current database data
    purchase_divide_orders = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrderItem,
            PurchaseOrder,
            BomItem,
            ProductionInstructionItem,
            Material,
            Supplier,
            Color,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(
            PurchaseOrder,
            PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id,
        )
        .outerjoin(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .outerjoin(
            ProductionInstructionItem,
            ProductionInstructionItem.production_instruction_item_id == BomItem.production_instruction_item_id,
        )
        .join(
            Material,
            Material.material_id == db.func.coalesce(
                PurchaseOrderItem.inbound_material_id,
                PurchaseOrderItem.material_id,
            ),
        )
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .outerjoin(Bom, BomItem.bom_id == Bom.bom_id)
        .outerjoin(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
        .outerjoin(ShoeType, OrderShoeType.shoe_type_id == ShoeType.shoe_type_id)
        .outerjoin(Color, ShoeType.color_id == Color.color_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_rid)
        .all()
    )

    purchase_divide_order_dict = {}
    size_purchase_divide_order_dict = {}
    os.makedirs(
        os.path.join(FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order"),
        exist_ok=True,
    )
    customer = (
        db.session.query(Customer)
        .join(Order, Order.customer_id == Customer.customer_id)
        .filter(Order.order_id == order_id)
        .first()
    )
    customer_name = customer.customer_name if customer else ""
    customer_brand = customer.customer_brand if customer else ""
    _hotsole_processed = set()

    for (
        purchase_divide_order,
        purchase_order_item,
        purchase_order,
        bom_item,
        production_instruction_item,
        material,
        supplier,
        color,
    ) in purchase_divide_orders:
        pdo_rid = purchase_divide_order.purchase_divide_order_rid
        # 按每项材料自身类别路由，规则同 _is_size_material
        if not _is_size_material(production_instruction_item, material):
            if pdo_rid not in purchase_divide_order_dict:
                purchase_divide_order_dict[pdo_rid] = {
                    "供应商": supplier.supplier_name,
                    "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                    "备注": purchase_divide_order.purchase_order_remark,
                    "环保要求": purchase_divide_order.purchase_order_environmental_request,
                    "发货地址": purchase_divide_order.shipment_address,
                    "交货期限": purchase_divide_order.shipment_deadline,
                    "客户名": customer_name,
                    "商标": customer_brand,
                    "订单信息": order_rid,
                    "seriesData": [],
                }
            _base_item = {
                "物品名称": (
                    material.material_name
                    + " "
                    + (purchase_order_item.material_model if purchase_order_item.material_model else "")
                    + " "
                    + (purchase_order_item.material_specification if purchase_order_item.material_specification else "")
                    + " "
                    + (purchase_order_item.color if purchase_order_item.color else "")
                ),
                "型号": (
                    material.material_name + " " + purchase_order_item.material_model
                    if purchase_order_item.material_model
                    else ""
                ),
                "类别": (
                    purchase_order_item.material_specification
                    if purchase_order_item.material_specification
                    else ""
                ),
                "数量": purchase_order_item.purchase_amount,
                "单位": material.material_unit,
                "备注": purchase_order_item.remark,
                "用途说明": "",
                # Internal fields used by split_zipper_orders (stripped before Excel output)
                "_material_name": material.material_name,
                "_shoe_color": (color.color_name if color else "") or "",
                "_material_color": purchase_order_item.color or "",
                "_model": purchase_order_item.material_model or "",
                "_spec": purchase_order_item.material_specification or "",
                "_factory_no": order_shoe_rid,
                "_material_type_id": material.material_type_id,
                "_zipper_pair_id": bom_item.zipper_pair_id if bom_item else None,
            }
            # 辅料：按配色拆分，使用 POI 自身字段（material_id/model/spec/color）查 BOM
            if material.material_type_id not in _ACCESSORY_SPLIT_EXCLUDE_TYPES:
                # 鞋眼按 (颜色,配对组) 拆分，配对鞋眼与单独鞋眼各自成行
                _split_by_pair = (
                    "鞋眼" in (material.material_name or "")
                    and "垫片" not in (purchase_order_item.material_model or "")
                )
                color_splits = _split_accessory_by_order_shoe(
                    purchase_order.order_shoe_id,
                    purchase_order_item,
                    bom_item,
                    split_by_pair=_split_by_pair,
                )
                for _shoe_color_name, _color_amount, _pair_id, _row_key in color_splits:
                    _item_copy = dict(_base_item)
                    _item_copy["数量"] = _color_amount
                    _item_copy["_shoe_color"] = _shoe_color_name or ""
                    _item_copy["_zipper_pair_id"] = _pair_id
                    _item_copy["_row_key"] = _row_key
                    purchase_divide_order_dict[pdo_rid]["seriesData"].append(_item_copy)
            else:
                # 面料/里料/化工：直接用 JOIN 到的配色
                _base_item["_shoe_color"] = (color.color_name if color else "") or ""
                purchase_divide_order_dict[pdo_rid]["seriesData"].append(_base_item)
        else:
            order_size_table = (
                db.session.query(Order)
                .filter(Order.order_id == order_id)
                .first()
                .order_size_table
            )
            order_size_table = json.loads(order_size_table) if order_size_table else {}
            batch_info_type = (
                db.session.query(BatchInfoType, Order)
                .join(Order, Order.batch_info_type_id == BatchInfoType.batch_info_type_id)
                .filter(Order.order_id == order_id)
                .first()
            )
            customer_size_map = {}
            for i in SHOESIZERANGE:
                size_name = getattr(batch_info_type.BatchInfoType, f"size_{i}_name", None)
                if size_name:
                    customer_size_map[size_name] = i
            if "客人码" not in order_size_table or not order_size_table["客人码"]:
                order_size_table["客人码"] = list(customer_size_map.keys())
            if "烫底" in material.material_name:
                size_values = order_size_table.get("大底", order_size_table["客人码"])
            elif _is_accessory_item(production_instruction_item, material):
                size_values = (
                    order_size_table.get("大底", order_size_table["客人码"])
                    if _is_size_accessory(production_instruction_item, material)
                    else order_size_table["客人码"]
                )
            elif "大底" in material.material_name:
                size_values = order_size_table.get("大底", order_size_table["客人码"])
            elif "中底" in material.material_name:
                size_values = order_size_table.get("中底", order_size_table["客人码"])
            elif "楦头" in material.material_name:
                size_values = order_size_table.get("楦头", order_size_table["客人码"])
            else:
                size_values = order_size_table["客人码"]
            if "烫底" in material.material_name:
                # 二次采购替换烫底厂家时，只改写 inbound_material_id（新供应商料号），
                # BOM 仍引用原料号。故按 BOM 原始 material_id 匹配，避免换厂后查不到
                # 烫底 BOM 行而漏掉烫底采购单。
                bom_material_id = (
                    bom_item.material_id if bom_item else purchase_order_item.material_id
                )
                # 烫底 BOM 行按 material_id 聚合所有颜色（不区分规格），故去重键也不能
                # 含规格，否则同一材料多规格会重复整组颜色行。
                hotsole_key = (pdo_rid, bom_material_id)
                if hotsole_key not in _hotsole_processed:
                    _hotsole_processed.add(hotsole_key)
                    hotsole_bom_rows = (
                        db.session.query(BomItem, Bom, Color)
                        .join(Bom, BomItem.bom_id == Bom.bom_id)
                        .join(OrderShoeType, Bom.order_shoe_type_id == OrderShoeType.order_shoe_type_id)
                        .join(ShoeType, ShoeType.shoe_type_id == OrderShoeType.shoe_type_id)
                        .join(Color, Color.color_id == ShoeType.color_id)
                        .filter(
                            Bom.total_bom_id == purchase_order.bom_id,
                            BomItem.material_id == bom_material_id,
                        )
                        .order_by(OrderShoeType.order_shoe_type_id, BomItem.bom_item_id)
                        .all()
                    )
                    # 通过 order_shoe_type_id 关联同鞋型的一次BOM（bom_type=0），
                    # 找到烫底大类（material_type='H'）中非烫底加工的材料作为「使用材料」
                    ost_to_second_bom_id = {
                        bom.order_shoe_type_id: bi.bom_id
                        for bi, bom, _ in hotsole_bom_rows
                    }
                    use_material_map = {}
                    if ost_to_second_bom_id:
                        use_material_rows = (
                            db.session.query(BomItem, Material, Bom, Supplier)
                            .join(Bom, BomItem.bom_id == Bom.bom_id)
                            .join(Material, BomItem.material_id == Material.material_id)
                            .join(Supplier, Material.material_supplier == Supplier.supplier_id)
                            .join(
                                ProductionInstructionItem,
                                BomItem.production_instruction_item_id == ProductionInstructionItem.production_instruction_item_id,
                            )
                            .filter(
                                Bom.order_shoe_type_id.in_(list(ost_to_second_bom_id.keys())),
                                Bom.bom_type == 0,
                                BomItem.material_id != bom_material_id,
                                ProductionInstructionItem.material_type == "H",
                            )
                            .order_by(BomItem.bom_item_id)
                            .all()
                        )
                        for um_bi, um_mat, um_bom, um_sup in use_material_rows:
                            second_bom_id = ost_to_second_bom_id.get(um_bom.order_shoe_type_id)
                            if second_bom_id and second_bom_id not in use_material_map:
                                use_material_map[second_bom_id] = (
                                    um_sup.supplier_name
                                    + um_mat.material_name
                                    + (" " + um_bi.material_model if um_bi.material_model else "")
                                    + (" " + um_bi.material_specification if um_bi.material_specification else "")
                                    + (" " + um_bi.bom_item_color if um_bi.bom_item_color else "")
                                )
                    hotsole_craft_map = _resolve_hotsole_crafts([r[0] for r in hotsole_bom_rows])
                    for hotsole_bi, _, color_row in hotsole_bom_rows:
                        obj = {
                            "物品名称": material.material_name,
                            "使用材料": use_material_map.get(hotsole_bi.bom_id, material.material_name),
                            "工厂型号": order_shoe_rid,
                            "鞋面颜色": color_row.color_name,
                            "工艺说明": hotsole_craft_map.get(hotsole_bi.bom_item_id, hotsole_bi.craft_name),
                            "备注": hotsole_bi.remark,
                        }
                        for index, size_value in enumerate(size_values):
                            customer_value = order_size_table["客人码"][index]
                            if customer_value in customer_size_map:
                                actual_size = customer_size_map[customer_value]
                                obj[size_value] = getattr(hotsole_bi, f"size_{actual_size}_total_usage", 0) or 0
                        size_dict_key = pdo_rid + "::烫底"
                        if size_dict_key not in size_purchase_divide_order_dict:
                            size_purchase_divide_order_dict[size_dict_key] = {
                                "供应商": supplier.supplier_name,
                                "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                                "备注": purchase_divide_order.purchase_order_remark,
                                "客户名": customer_name,
                                "商标": customer_brand,
                                "环保要求": purchase_divide_order.purchase_order_environmental_request,
                                "发货地址": purchase_divide_order.shipment_address,
                                "交货期限": purchase_divide_order.shipment_deadline,
                                "订单信息": order_rid,
                                "pdo_rid": pdo_rid,
                                "分类": "烫底",
                                "seriesData": [],
                            }
                        size_purchase_divide_order_dict[size_dict_key]["seriesData"].append(obj)
                continue
            elif _is_size_accessory(production_instruction_item, material):
                size_dict_key = pdo_rid + "::辅料尺码"
                if size_dict_key not in size_purchase_divide_order_dict:
                    size_purchase_divide_order_dict[size_dict_key] = {
                        "供应商": supplier.supplier_name,
                        "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                        "备注": purchase_divide_order.purchase_order_remark,
                        "客户名": customer_name,
                        "商标": customer_brand,
                        "环保要求": purchase_divide_order.purchase_order_environmental_request,
                        "发货地址": purchase_divide_order.shipment_address,
                        "交货期限": purchase_divide_order.shipment_deadline,
                        "订单信息": order_rid,
                        "pdo_rid": pdo_rid,
                        "分类": "辅料尺码",
                        "seriesData": [],
                    }
                size_purchase_divide_order_dict[size_dict_key]["seriesData"].extend(
                    _build_size_accessory_rows(
                        purchase_order,
                        purchase_order_item,
                        bom_item,
                        material,
                        order_shoe_rid,
                        size_values,
                        order_size_table,
                        customer_size_map,
                    )
                )
                continue
            else:
                # 尺码面料（S）没有单独的物品名称列，把名称/型号/规格/颜色合并填入型号列
                is_size_fabric = (
                    production_instruction_item is not None
                    and production_instruction_item.material_type == "S"
                )
                item_full_name = (
                    material.material_name
                    + " "
                    + ((bom_item.material_model if bom_item else purchase_order_item.material_model) or "")
                    + " "
                    + ((bom_item.material_specification if bom_item else purchase_order_item.material_specification) or "")
                    + " "
                    + ((bom_item.bom_item_color if bom_item else purchase_order_item.color) or "")
                )
                obj = {
                    "物品名称": item_full_name,
                    "型号": (
                        item_full_name
                        if is_size_fabric
                        else (
                            material.material_name + " " + purchase_order_item.material_model
                            if purchase_order_item.material_model
                            else ""
                        )
                    ),
                    "类别": (
                        ""
                        if is_size_fabric
                        else (
                            purchase_order_item.material_specification
                            or (
                                (purchase_order_item.color or "")
                                if ("大底" in material.material_name or "中底" in material.material_name)
                                else ""
                            )
                        )
                    ),
                    "备注": (bom_item.remark if bom_item else purchase_order_item.remark),
                }
                for index, size_value in enumerate(size_values):
                    customer_value = order_size_table["客人码"][index]
                    if customer_value in customer_size_map:
                        actual_size = customer_size_map[customer_value]
                        obj[size_value] = getattr(purchase_order_item, f"size_{actual_size}_purchase_amount", 0)
            # 面料(S)用客人码、底材(O/M)用大底码，尺码列不同，需拆成两张单独导出
            size_group = "面料" if is_size_fabric else "底材"
            size_dict_key = pdo_rid + "::" + size_group
            if size_dict_key not in size_purchase_divide_order_dict:
                size_purchase_divide_order_dict[size_dict_key] = {
                    "供应商": supplier.supplier_name,
                    "日期": datetime.datetime.now().strftime("%Y-%m-%d"),
                    "备注": purchase_divide_order.purchase_order_remark,
                    "客户名": customer_name,
                    "商标": customer_brand,
                    "环保要求": purchase_divide_order.purchase_order_environmental_request,
                    "发货地址": purchase_divide_order.shipment_address,
                    "交货期限": purchase_divide_order.shipment_deadline,
                    "订单信息": order_rid,
                    "pdo_rid": pdo_rid,
                    "分类": size_group,
                    "seriesData": [],
                }
            size_purchase_divide_order_dict[size_dict_key]["seriesData"].append(obj)

    generated_files = []
    # Split into standard, zipper 辅料订购单, and other 辅料订购单 formats
    standard_pdo_dict, zipper_pdo_dict, other_acc_pdo_dict = split_second_purchase_orders(
        purchase_divide_order_dict,
        _get_shoe_color_rank(order_shoe_info.PurchaseOrder.order_shoe_id),
    )
    template_path = os.path.join(FILE_STORAGE_PATH, "标准采购订单.xlsx")
    size_template_path = os.path.join(FILE_STORAGE_PATH, "新标准采购订单尺码版.xlsx")
    hotsole_template_path = os.path.join(FILE_STORAGE_PATH, "烫底标准采购订单.xlsx")
    for pdo_rid, data in standard_pdo_dict.items():
        if not data["seriesData"]:
            continue
        new_file_path = os.path.join(
            FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order",
            pdo_rid + "_" + data["供应商"] + ".xlsx",
        )
        generate_excel_file(template_path, new_file_path, data)
        generated_files.append(new_file_path)
    for pdo_rid, data in zipper_pdo_dict.items():
        new_file_path = os.path.join(
            FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order",
            pdo_rid + "_" + data["供应商"] + "_拉链.xlsx",
        )
        generate_accessory_purchase_order(new_file_path, data)
        generated_files.append(new_file_path)
    for pdo_rid, data in other_acc_pdo_dict.items():
        new_file_path = os.path.join(
            FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order",
            pdo_rid + "_" + data["供应商"] + "_辅料.xlsx",
        )
        generate_accessory_purchase_order(new_file_path, data)
        generated_files.append(new_file_path)
    shoe_size_names = get_order_batch_type_helper(order_id)
    for pdo_rid, data in size_purchase_divide_order_dict.items():
        file_suffix = "_" + data.get("分类", "") if data.get("分类") else ""
        new_file_path = os.path.join(
            FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order",
            data.get("pdo_rid", pdo_rid) + "_" + data["供应商"] + file_suffix + ".xlsx",
        )
        data["shoe_size_names"] = shoe_size_names
        if "烫底" in data["seriesData"][0]["物品名称"]:
            generate_hotsole_excel_file(hotsole_template_path, new_file_path, data)
        else:
            generate_size_excel_file(size_template_path, new_file_path, data)
        generated_files.append(new_file_path)
    zip_file_path = os.path.join(
        FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order", "二次采购订单.zip",
    )
    with zipfile.ZipFile(zip_file_path, "w") as zipf:
        for file in generated_files:
            filename = os.path.basename(file)
            pdo_rid = filename.split("_")[0]
            if len(pdo_rid) >= 5 and pdo_rid[-5] == "S":
                zipf.write(file, filename)
    new_name = order_rid + "_" + order_shoe_rid + "_二次采购订单.zip"
    return send_file(zip_file_path, as_attachment=True, download_name=new_name)


@second_purchase_bp.route("/secondpurchase/downloadmaterialstatistics", methods=["GET"])
def download_material_statistics():
    order_rid = request.args.get("orderrid")
    order_shoe_rid = request.args.get("ordershoerid")

    order_shoe_info = (
        db.session.query(PurchaseOrder, OrderShoe, Order, Shoe)
        .join(OrderShoe, OrderShoe.order_shoe_id == PurchaseOrder.order_shoe_id)
        .join(Order, Order.order_id == PurchaseOrder.order_id)
        .join(Shoe, Shoe.shoe_id == OrderShoe.shoe_id)
        .filter(Order.order_rid == order_rid, Shoe.shoe_rid == order_shoe_rid)
        .filter(PurchaseOrder.purchase_order_type == "S")
        .first()
    )
    if not order_shoe_info:
        return jsonify({"message": "采购订单未找到"}), 404

    purchase_order_rid = order_shoe_info.PurchaseOrder.purchase_order_rid
    order_id = order_shoe_info.Order.order_id
    customer_name = (
        db.session.query(Customer)
        .join(Order, Order.customer_id == Customer.customer_id)
        .filter(Order.order_id == order_id)
        .first()
        .customer_name
    )

    rows = (
        db.session.query(
            PurchaseDivideOrder,
            PurchaseOrder,
            PurchaseOrderItem,
            BomItem,
            Material,
            Supplier,
        )
        .join(
            PurchaseOrderItem,
            PurchaseDivideOrder.purchase_divide_order_id == PurchaseOrderItem.purchase_divide_order_id,
        )
        .join(PurchaseOrder, PurchaseDivideOrder.purchase_order_id == PurchaseOrder.purchase_order_id)
        .join(BomItem, PurchaseOrderItem.bom_item_id == BomItem.bom_item_id)
        .join(Material, PurchaseOrderItem.inbound_material_id == Material.material_id)
        .join(Supplier, Material.material_supplier == Supplier.supplier_id)
        .filter(PurchaseOrder.purchase_order_rid == purchase_order_rid)
        .all()
    )
    materials_data = [
        {
            "supplier_name": supplier.supplier_name,
            "material_name": material.material_name,
            "model": purchase_order_item.material_model or "",
            "specification": purchase_order_item.material_specification or "",
            "color": purchase_order_item.color or "",
            "approval_amount": purchase_order_item.approval_amount,
            "purchase_amount": purchase_order_item.purchase_amount,
        }
        for _, _, purchase_order_item, _, material, supplier in rows
    ]

    template_path = os.path.join(FILE_STORAGE_PATH, "材料统计表模板.xlsx")
    tmp_path = os.path.join(
        FILE_STORAGE_PATH, order_rid, order_shoe_rid, "purchase_order", "二次材料统计表.xlsx"
    )
    os.makedirs(os.path.dirname(tmp_path), exist_ok=True)
    generate_material_statistics_file(
        template_path=template_path,
        save_path=tmp_path,
        order_rid=order_rid,
        order_shoe_rid=order_shoe_rid,
        customer_name=customer_name,
        materials_data=materials_data,
    )
    buf = io.BytesIO()
    with open(tmp_path, "rb") as f:
        buf.write(f.read())
    buf.seek(0)
    new_name = order_rid + "_" + order_shoe_rid + "_二次材料统计表.xlsx"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=new_name,
    )


@second_purchase_bp.route("/logistics/getallunit", methods=["GET"])
def get_all_unit():
    units = db.session.query(Unit).all()
    result = [{"label": unit.unit_name, "value": unit.unit_name} for unit in units]
    return jsonify(result)
