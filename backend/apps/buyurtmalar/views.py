from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.db.models import Count, Q
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.auth_app.models import Foydalanuvchi, audit_yoz
from apps.narxnoma.models import TARMOQ_CHOICES
from apps.sms_app import xodim_xabar
from apps.sms_app.gateway import sms_yubor
from apps.sms_app.models import SmsXabar
from .models import Buyurtma, BuyurtmaFoto
from .serializers import BuyurtmaSerializer


def _xizmat(b):
    """Xizmat nomi xabarlar uchun — doim o'zbekcha (`xizmat_nomi` maydoni bazada bo'sh bo'lishi mumkin)."""
    from django.utils import translation
    with translation.override('uz'):
        return str(b.get_xizmat_display())


def _sms_yuborish(mijoz, matn):
    if mijoz:
        SmsXabar.objects.create(mijoz=mijoz, matn=matn)
        sms_yubor(mijoz.telefon, matn)


def _admin_mi(user):
    return getattr(user, 'rol', None) == 'admin'


def _ruxsat_yoq():
    return Response({'detail': _("Bu amal uchun ruxsat yo'q")}, status=403)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def buyurtmalar_list(request):
    user = request.user

    if request.method == 'GET':
        qs = Buyurtma.objects.select_related('mijoz', 'xodim', 'tasdiq_kim').prefetch_related('xizmatlar', 'shartnomalar')

        if user.rol == 'admin':
            holat = request.query_params.get('holat')
            tuman = request.query_params.get('tuman')
            if holat:
                qs = qs.filter(holat=holat)
            if tuman:
                qs = qs.filter(tuman=tuman)
        elif user.rol == 'xodim':
            holat = request.query_params.get('holat')
            qs = qs.filter(xodim=user)
            if holat:
                qs = qs.filter(holat=holat)
        else:
            qs = qs.filter(mijoz=user)

        # Ichki narxlar (xizmatlar, tasdiqlangan summa) mijozga berilmaydi
        ser = BuyurtmaSerializer(qs, many=True,
                                 context={'narx_korsat': user.rol in ('admin', 'xodim')})
        return Response(ser.data)

    # POST — mijoz buyurtma beradi
    data = request.data.copy()
    ser = BuyurtmaSerializer(data=data)
    if ser.is_valid():
        obyekt = ser.validated_data.get('obyekt')
        if obyekt and obyekt.mijoz_id != user.id:
            return Response({'detail': _('Obyekt sizga tegishli emas')}, status=403)
        # Manzil/tumanni `Buyurtma.save()` o'zi to'ldiradi: mijoz kiritgan
        # qiymat → obyektniki → profildagisi. Bu yerda ularni MAJBURAN
        # profildagiga tenglash mumkin emas edi: `save(**kwargs)` argumentlari
        # validated_data ustidan yozilib, mijoz ariza uchun kiritgan boshqa
        # manzil jimgina yo'qolardi (ilovadagi manzil maydoni ishlamasdi).
        # Narx tarmog'ini mijoz tanlamaydi: korxona (sanoat, biznes) -> ulgurji, qolgani -> aholi.
        # Administrator keyin o'zgartira oladi.
        tarmoq = 'ulgurji' if getattr(user, 'mulk_turi', '') == 'korxona' else 'aholi'
        tolov_usuli = request.data.get('tolov_usuli') or ''
        if tolov_usuli not in ('', 'naqd', 'otkazma'):
            return Response({'detail': _("To'lov usuli noto'g'ri")}, status=400)
        tanlangan = request.data.get('xizmatlar')
        aksiya_maydonlari = {}
        promokod = str(request.data.get('promokod') or '').strip().upper()
        if promokod:
            # Seshanba aksiyasi: seshanba 00:00 dan 50 soat (payshanba 02:00 gacha), shu haftaning 2 ta xizmatiga
            from apps.narxnoma.models import amaldagi_aksiya
            aksiya = amaldagi_aksiya()
            if not aksiya or promokod != settings.SESHANBA_PROMOKOD:
                return Response({'detail': _("Promokod noto'g'ri yoki muddati o'tgan "
                                             "(seshanba 00:00 dan payshanba 02:00 gacha amal qiladi)"),
                                 'maydon': 'promokod'}, status=400)
            aksiya_maydonlari = {'promokod': promokod, 'chegirma_foiz': settings.SESHANBA_FOIZ,
                                 'aksiya_qatorlar': aksiya.qator_idlari()}
        with transaction.atomic():
            b = ser.save(mijoz=user, tarmoq=tarmoq, tolov_usuli=tolov_usuli, **aksiya_maydonlari)
            # Mijoz narxnomadan xizmat tanlagan bo'lsa — buyurtmaga biriktiriladi (usta tayyor holda ko'radi,
            # yakuniy summani u tasdiqlaydi)
            if tanlangan:
                from .xizmatlar import xizmatlarni_yoz
                xato = xizmatlarni_yoz(b, tanlangan, user)
                if xato:
                    transaction.set_rollback(True)
                    return Response({'detail': xato}, status=400)
        _sms_yuborish(user, f"Buyurtmangiz qabul qilindi! #{b.id} — {_xizmat(b)}. Tez orada bog'lanamiz.")
        # Telefon: mijoz arizada yozgan aloqa raqami birinchi (xodim shunga qo'ng'iroq qiladi);
        # hisobidagi raqam boshqacha bo'lsa — u ham ko'rsatiladi
        aloqa = b.mijoz_telefon or user.telefon
        if user.telefon and user.telefon != aloqa:
            aloqa = f"{aloqa} (hisobdagi raqami: {user.telefon})"
        xodim_xabar.yangi_ariza(b.xizmat, f"Yangi buyurtma #{b.id} — {_xizmat(b)}",
                                b.mijoz_ism or user.ism, aloqa, b.manzil or b.tuman, b.tavsif)
        return Response(BuyurtmaSerializer(b).data, status=201)
    return Response(ser.errors, status=400)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def statistika(request):
    # Umumiy biznes statistikasi — faqat admin uchun
    if not _admin_mi(request.user):
        return _ruxsat_yoq()

    # Bu hisobot butun Buyurtma jadvalini skanerlaydi. Raqamlar bir necha
    # daqiqa eskirsa muammo emas, shuning uchun keshlanadi. Kesh muddati
    # settings.STATISTIKA_KESH_SONIYA — umumiy (Redis) kesh yo'q bo'lsa 0,
    # ya'ni keshlash o'chiq (LocMemCache har workerda alohida bo'lgani uchun
    # aks holda har worker turlicha eski raqam ko'rsatardi).
    muddat = getattr(settings, 'STATISTIKA_KESH_SONIYA', 0)
    if muddat:
        keshdan = cache.get('buyurtma_statistika')
        if keshdan is not None:
            return Response(keshdan)

    qs = Buyurtma.objects.all()

    # Beshta son bitta so'rovda (avval 5 ta alohida COUNT edi)
    b_stat = qs.aggregate(
        jami=Count('id'),
        yangi=Count('id', filter=Q(holat='yangi')),
        qabul=Count('id', filter=Q(holat='qabul')),
        jarayonda=Count('id', filter=Q(holat='bajarilmoqda')),
        bajarildi=Count('id', filter=Q(holat='bajarildi')),
    )
    foydalanuvchi_stat = Foydalanuvchi.objects.aggregate(
        xodimlar=Count('id', filter=Q(rol='xodim', holat='faol')),
        mijozlar=Count('id', filter=Q(rol='mijoz')),
    )

    tuman_stat = list(
        qs.values('tuman').annotate(
            jami=Count('id'),
            bajarildi=Count('id', filter=Q(holat='bajarildi'))
        ).order_by('-jami')
    )

    # Har xodim uchun alohida COUNT o'rniga bitta annotate'li so'rov
    xodim_stat = [
        {
            'id': x['id'],
            'ism': x['ism'] or x['telefon'],
            'tuman': x['tuman'],
            'ishlari': x['ishlari'],
        }
        for x in Foydalanuvchi.objects.filter(rol='xodim').annotate(
            ishlari=Count('xodim_buyurtmalari',
                          filter=Q(xodim_buyurtmalari__holat='bajarildi'))
        ).order_by('-ishlari').values('id', 'ism', 'telefon', 'tuman', 'ishlari')
    ]

    natija = {
        'jami': b_stat['jami'],
        'yangi': b_stat['yangi'],
        'qabul': b_stat['qabul'],
        'jarayonda': b_stat['jarayonda'],
        'bajarildi': b_stat['bajarildi'],
        'xodimlar_soni': foydalanuvchi_stat['xodimlar'],
        'mijozlar_soni': foydalanuvchi_stat['mijozlar'],
        'tuman_stat': tuman_stat,
        'xodim_stat': xodim_stat,
    }
    if muddat:
        cache.set('buyurtma_statistika', natija, muddat)
    return Response(natija)


@api_view(['POST', 'PATCH'])
@permission_classes([IsAuthenticated])
def buyurtma_update(request, pk):
    try:
        b = Buyurtma.objects.get(pk=pk)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Topilmadi')}, status=404)

    # Holatni admin yoki shu buyurtmaga tayinlangan xodim o'zgartiradi.
    # Mijoz faqat o'z buyurtmasini bekor qila oladi.
    user = request.user
    holat = request.data.get('holat')
    if not (_admin_mi(user) or b.xodim_id == user.id):
        if not (b.mijoz_id == user.id and holat == 'bekor'):
            return _ruxsat_yoq()
        if b.holat in ('bajarildi', 'bekor'):
            return Response({'detail': _('Bu buyurtmani bekor qilib bo\'lmaydi')}, status=400)

    # Narx tarmog'ini faqat administrator o'zgartiradi. Buyurtmada boshqa tarmoq
    # xizmatlari bo'lsa, o'zgartirib bo'lmaydi (narxlar aralashib ketmasin).
    tarmoq = request.data.get('tarmoq')
    if tarmoq is not None:
        if not _admin_mi(user):
            return _ruxsat_yoq()
        if tarmoq not in dict(TARMOQ_CHOICES):
            return Response({'detail': _("Tarmoq noto'g'ri")}, status=400)
        if tarmoq != b.tarmoq:
            if b.xizmatlar.exists():
                return Response({'detail': _("Buyurtmada xizmatlar bor. Avval ularni olib tashlang")}, status=409)
            b.tarmoq = tarmoq
            b.save(update_fields=['tarmoq', 'yangilangan'])
            audit_yoz(request, 'buyurtma_tarmoq', f'#{b.id}: tarmoq -> {tarmoq}')

    if holat:
        b.holat = holat
        b.save()
    return Response(BuyurtmaSerializer(b).data)


def xodim_tayinla(request, b, xodim, izoh=""):
    """Buyurtmani xodimga biriktiradi va xodim bilan mijozga xabar yuboradi.
    Administrator ham, operatorlar ham (operator.py) shuni ishlatadi — qoida bitta."""
    b.xodim = xodim
    b.holat = 'yangi'
    b.save()
    audit_yoz(request, "buyurtma_tayinlandi", f"#{b.id} -> {xodim.ism or xodim.telefon}{izoh}")

    _sms_yuborish(xodim, f"Sizga yangi buyurtma tayinlandi! #{b.id} — {_xizmat(b)}. Manzil: {b.manzil or b.tuman}")
    _sms_yuborish(b.mijoz, f"#{b.id} buyurtmangizga xodim tayinlandi: {xodim.ism}. Tez orada siz bilan bog'lanadi.")


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def tayinlash(request, pk):
    # Xodim tayinlash — faqat admin
    if not _admin_mi(request.user):
        return _ruxsat_yoq()
    try:
        b = Buyurtma.objects.get(pk=pk)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Buyurtma topilmadi')}, status=404)

    xodim_id = request.data.get('xodim_id')
    try:
        xodim = Foydalanuvchi.objects.get(pk=xodim_id, rol='xodim')
    except Foydalanuvchi.DoesNotExist:
        return Response({'detail': _('Xodim topilmadi')}, status=404)

    xodim_tayinla(request, b, xodim)
    return Response(BuyurtmaSerializer(b).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def qabul(request, pk):
    try:
        b = Buyurtma.objects.get(pk=pk, xodim=request.user)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Buyurtma topilmadi')}, status=404)

    b.holat = 'qabul'
    b.save()
    _sms_yuborish(b.mijoz, f"#{b.id} buyurtmangiz xodim tomonidan qabul qilindi. Tez orada borishadi.")
    xodim_xabar.ish_holati(b, _ish_matni(b, "✅ qabul qildi"))
    return Response(BuyurtmaSerializer(b).data)


def _ish_matni(b, amal):
    xodim = (b.xodim.ism or b.xodim.telefon) if b.xodim_id else 'Xodim'
    mijoz = ' '.join(x for x in (b.mijoz_ism, b.mijoz_telefon) if x)
    return (f"{xodim} {amal}: #{b.id} — {_xizmat(b)}\n"
            f"👤 {mijoz or '—'}\n📍 {b.manzil or b.tuman or '—'}")


# Xodim bosqichlari: qaysi holatdan qaysi holatga o'tsa bo'ladi
BOSQICH_OTISH = {
    'yolda': ('qabul',),
    'bajarilmoqda': ('qabul', 'yolda'),
}
BOSQICH_MATNI = {
    'yolda': ("🚗 yo'lga chiqdi", "#{id} buyurtmangiz bo'yicha usta yo'lga chiqdi. Tez orada yetib boradi."),
    'bajarilmoqda': ("🔧 yetib bordi va ishni boshladi", "#{id} buyurtmangiz bo'yicha usta yetib keldi va ishni boshladi."),
}


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def bosqich(request, pk):
    """Xodim: «Yo'lga chiqdim» (yolda) va «Yetib keldim — ishni boshladim» (bajarilmoqda)."""
    try:
        b = Buyurtma.objects.select_related('xodim').get(pk=pk, xodim=request.user)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Buyurtma topilmadi')}, status=404)
    holat = request.data.get('holat')
    if holat not in BOSQICH_OTISH:
        return Response({'detail': _("Holat noto'g'ri")}, status=400)
    if b.holat not in BOSQICH_OTISH[holat]:
        return Response({'detail': _("Avval oldingi bosqichni bajaring")}, status=409)
    b.holat = holat
    b.save()
    operatorga, mijozga = BOSQICH_MATNI[holat]
    _sms_yuborish(b.mijoz, mijozga.format(id=b.id))
    xodim_xabar.ish_holati(b, _ish_matni(b, operatorga))
    return Response(BuyurtmaSerializer(b).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def natija(request, pk):
    try:
        b = Buyurtma.objects.get(pk=pk, xodim=request.user)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Buyurtma topilmadi')}, status=404)

    # Natija faqat ish ketayotgan buyurtmaga kiritiladi (yangi, yakunlangan yoki bekor qilinganga — yo'q)
    if b.holat not in NATIJA_HOLATLARI:
        return Response({'detail': _("Bu buyurtmaga natija kiritib bo'lmaydi (holati: %(h)s)")
                         % {'h': b.get_holat_display()}}, status=400)
    oldingi = b.holat
    b.natija = str(request.data.get('natija', '') or '')[:1000]
    b.natija_soat = request.data.get('natija_soat') or None
    b.material = str(request.data.get('material', '') or '')[:500]
    # Xodim ishni o'zi YAKUNLAMAYDI: «Ishni tugatdim» → to'lov kutiladi. Buyurtma to'lov to'liq
    # qabul qilingach (Click / tasdiqlangan chek / Ruxsora qabul qilgan tushum) yakunlanadi (yakun.py).
    # Boshqa har qanday qiymat (eski panelning «qisman», «kerak» va h.k.) holatni o'zgartirmaydi —
    # faqat izoh saqlanadi; xodim buyurtmani bu yo'l bilan bekor qila yoki noto'g'ri holatga o'tkaza olmaydi.
    if request.data.get('holat', 'bajarildi') == 'bajarildi':
        holat = 'tolov_kutilmoqda'
    else:
        holat = oldingi if oldingi == 'tolov_kutilmoqda' else 'bajarilmoqda'
    b.holat = holat
    b.natija_sana = timezone.now()
    b.save()

    if holat == 'tolov_kutilmoqda' and oldingi != 'tolov_kutilmoqda':
        natija_matni = f"\n📝 {b.natija[:200]}" if b.natija else ''
        if b.tolandi:                                  # oldindan to'langan — darhol yakunlanadi
            xodim_xabar.ish_holati(b, _ish_matni(b, "🏁 ishni tugatdi") + natija_matni)
            from .yakun import tolov_yakuni
            tolov_yakuni(b.id)
            b.refresh_from_db()
        else:
            _sms_yuborish(b.mijoz, f"#{b.id} buyurtmangiz bo'yicha ish bajarildi ✓ "
                                   f"Natija: {b.natija[:80] if b.natija else '—'}. To'lovdan so'ng buyurtma yakunlanadi.")
            xodim_xabar.ish_holati(b, _ish_matni(b, "🏁 ishni tugatdi — to'lov kutilmoqda") + natija_matni)

    return Response(BuyurtmaSerializer(b).data)


# «Ishni tugatdim» / natija kiritish mumkin bo'lgan holatlar
NATIJA_HOLATLARI = ('qabul', 'yolda', 'bajarilmoqda', 'tolov_kutilmoqda')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def foto_yuklash(request, pk):
    try:
        b = Buyurtma.objects.get(pk=pk)
    except Buyurtma.DoesNotExist:
        return Response({'detail': _('Buyurtma topilmadi')}, status=404)

    # Rasmni admin, tayinlangan xodim yoki buyurtma egasi yuklaydi
    user = request.user
    if not (_admin_mi(user) or b.xodim_id == user.id or b.mijoz_id == user.id):
        return _ruxsat_yoq()

    rasmlar = request.FILES.getlist('rasmlar')
    if not rasmlar:
        return Response({'detail': _('Rasm tanlanmadi')}, status=400)

    tur = request.data.get('tur', 'ish')
    fotolar = [BuyurtmaFoto(buyurtma=b, rasm=r, tur=tur) for r in rasmlar]
    BuyurtmaFoto.objects.bulk_create(fotolar)
    return Response({'yuklandi': len(rasmlar)})
