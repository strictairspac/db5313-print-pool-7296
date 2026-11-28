from fastapi import APIRouter, Depends

from src.schemas.workflow import BookingForm, CapacityForm, VoucherForm
from src.services import booking
from src.services.security import current_user, operator, reviewer

router = APIRouter()


# --- 回放凭证 ------------------------------------------------------------- #
@router.get('/vouchers')
def list_vouchers(_=Depends(current_user)):
    return booking.list_vouchers()


@router.post('/vouchers', status_code=201)
def sign_voucher(form: VoucherForm, actor=Depends(operator)):
    return booking.register_voucher(form, actor)


@router.post('/vouchers/{code}/revoke')
def revoke_voucher(code: str, actor=Depends(reviewer)):
    return booking.revoke_voucher(code, actor)


# --- 连接预订 ------------------------------------------------------------- #
@router.get('/bookings')
def list_bookings(_=Depends(current_user)):
    return booking.list_bookings()


@router.post('/bookings', status_code=201)
def make_booking(form: BookingForm, actor=Depends(operator)):
    return booking.request_booking(form, actor)


@router.get('/bookings/{request_no}')
def booking_result(request_no: str, _=Depends(current_user)):
    return booking.get_booking(request_no)


# --- 值班扩容余量 ---------------------------------------------------------- #
@router.get('/capacity')
def read_capacity(_=Depends(current_user)):
    return booking.current_capacity()


@router.put('/capacity')
def update_capacity(form: CapacityForm, actor=Depends(reviewer)):
    return booking.set_capacity(form.headroom, actor)
